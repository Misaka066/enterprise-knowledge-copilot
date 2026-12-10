"""中文分词:为 PostgreSQL FTS 提供 jieba 切词。

PG 的 `to_tsvector('simple', ...)` 按空白/标点切词,对**没有空格**的中文整句
只会产出一个 token(例:`'差旅报销制度'` → 1 个 lexeme),导致 `报销`/`员工`
之类的部分查询恒不命中,混合检索的关键词一路退化为空。

解决办法:索引侧与查询侧都先用 jieba 把中文切成空格分隔的 token,再交给
`'simple'` 配置。英文/数字本就有空格,jieba 基本原样返回,因此同一函数可同时
兼顾中英文,无需按语言分流。

`jieba` 为**惰性 import**:无依赖环境(部分 CI/单测)在 import 期不应崩溃,
缺失时 `segment()` 退化为原文(英文仍可被 'simple' 正常分词;中文召回降级但
不致命),保证可运行。
"""
import re

from sqlalchemy import func, literal_column
from sqlalchemy.dialects.postgresql import TSVECTOR

# 仅保留 字母/数字/中日韩 字符作为查询 token,剔除标点 —— 这些标点是 to_tsquery
# 的保留字符(& | ! ( ) : * 等),不清洗会触发 tsquery 语法错误。
# 覆盖:基本拉丁字母数字、CJK 统一表意 + 扩展 A、平/片假名、谚文音节。
_TOKEN_RE = re.compile(r"[0-9A-Za-z一-鿿㐀-䶿぀-ヿ가-힯]+")
_WS_RE = re.compile(r"\s+")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_CHECKBOX_LINE_RE = re.compile(r"^\s*[-*]\s*\[[ xX]\]\s*.*$")
_BOILERPLATE_HEADER_RE = re.compile(
    r"^\s*(?:[#>*\s-]*)(?:申请人|提交人|报障人|部门|所属部门|工单编号|单号|提交时间|联系邮箱|联系方式|"
    r"checklist|ai\s+assistance\s+disclosure|trac\s+ticket\s+number|reporter|department|created\s+at)\s*[:：].*$",
    re.IGNORECASE,
)
_DIVIDER_LINE_RE = re.compile(r"^\s*[-_=*]{3,}\s*$")
_POLITE_PREFIX_RE = re.compile(
    r"^(?:你好|您好|请问一下|请问|麻烦帮我查一下|麻烦帮我查下|麻烦查一下|麻烦问一下|麻烦问下|帮我查一下|帮我查下|我想问一下|我想了解一下|咨询一下|问一下|请教一下)[,，、:：\s]*"
)
_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9]+(?:[_.-][A-Za-z0-9]+)+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")

FTS_INDEX_MODES = ("legacy_contextual", "weighted_clean")

# 词法检索轻停用词表：仅过滤对区分子文档几乎零信息的虚词/疑问词，避免淹没稀有术语。
_LEXICAL_STOPWORDS = frozenset(
    {
        "的", "了", "吗", "呢", "吧", "啊", "呀", "么", "着", "过",
        "是", "在", "有", "和", "与", "及", "或", "并", "被", "把",
        "对", "给", "向", "从", "到", "为", "以", "于", "之", "而",
        "我", "我们", "你", "您", "他", "她", "它", "他们", "这个", "那个",
        "什么", "怎么", "如何", "怎样", "为什么", "哪些", "哪个", "哪里", "多少", "是否", "能否", "可以",
        "请问", "麻烦", "帮我", "一下", "一下下", "关于", "需要", "应该", "怎么弄", "怎么办",
        "the", "a", "an", "is", "are", "was", "were", "be", "to", "of", "in", "on", "for", "with",
        "how", "what", "where", "when", "why", "which", "who", "can", "could", "should", "would",
        "do", "does", "did", "please", "help", "me", "my", "our", "this", "that", "it",
    }
)


def _normalize_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _try_import_jieba():
    try:
        import jieba  # noqa: PLC0415 - 惰性 import,避免无依赖环境 import 期失败
    except ImportError:
        return None
    return jieba


def segment(text: str) -> str:
    """把文本切成空格分隔的 token 串,供 `to_tsvector('simple', ...)` 使用。

    jieba 不可用时退化为原文(空白归一)。
    """
    if not text or not text.strip():
        return ""
    jieba = _try_import_jieba()
    if jieba is None:
        return _normalize_ws(text)
    tokens = (token for token in jieba.cut(text) if token.strip())
    return _normalize_ws(" ".join(tokens))


def query_tokens(text: str) -> list[str]:
    """分词并清洗为可安全拼进 `to_tsquery('simple', ...)` 的 token 列表。

    - 仅保留字母/数字/CJK(剔除标点等 tsquery 保留字符);
    - 统一小写(对齐 'simple' 配置的 lexeme 折叠);
    - 去重保序。
    返回空列表表示应回退到 `websearch_to_tsquery`。
    """
    segmented = segment(text)
    seen: set[str] = set()
    tokens: list[str] = []
    for raw in segmented.split():
        for match in _TOKEN_RE.findall(raw):
            lexeme = match.lower()
            if lexeme not in seen:
                seen.add(lexeme)
                tokens.append(lexeme)
    return tokens


def strip_query_boilerplate(text: str) -> str:
    """剥离词法查询侧的工单/邮件模板头、复选框、HTML 注释与礼貌套话前缀。

    仅用于关键词检索路径，绝不改写展示问题、向量查询或生成提示词。
    若剥离后为空，回退原文，避免合法短查询被误清。
    """
    if not text or not text.strip():
        return ""
    cleaned = _HTML_COMMENT_RE.sub(" ", text)
    kept_lines: list[str] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _CHECKBOX_LINE_RE.match(line):
            continue
        if _BOILERPLATE_HEADER_RE.match(line):
            continue
        if _DIVIDER_LINE_RE.match(line):
            continue
        # 去除 Markdown 标题前缀 # 符号，保留正文语义词。
        line = re.sub(r"^#{1,6}\s+", "", line)
        kept_lines.append(line)
    body = _normalize_ws(" ".join(kept_lines))
    # 循环剥离叠用的礼貌前缀（如 "你好，请问一下..."）。
    for _ in range(3):
        updated = _POLITE_PREFIX_RE.sub("", body).strip()
        if updated == body:
            break
        body = updated
    return body or _normalize_ws(text)


def extract_exact_identifiers(text: str) -> list[str]:
    """按正文中的出现顺序提取复合标识符，保留首次匹配的大小写。"""
    identifiers: dict[str, str] = {}
    for ident in _IDENTIFIER_RE.findall(strip_query_boilerplate(text)):
        identifiers.setdefault(ident.lower(), ident)
    return list(identifiers.values())


def _expand_identifier_subtokens(token: str) -> list[str]:
    """保留完整标识符的同时，为蛇形/连字符/驼峰标识符补充子词。"""
    parts: list[str] = []
    for piece in re.split(r"[_.-]+", token):
        if not piece:
            continue
        camel_split = _CAMEL_BOUNDARY_RE.split(piece)
        for sub in camel_split:
            lowered = sub.lower()
            if len(lowered) >= 2 and lowered != token.lower():
                parts.append(lowered)
    return parts


def lexical_query_tokens(
    text: str,
    *,
    extra_anchors: list[str] | None = None,
) -> list[str]:
    """面向 BM25/词法检索的分词：模板清洗 + 标识符保护/拆子词 + 轻停用词过滤。"""
    stripped = strip_query_boilerplate(text)
    ordered: list[str] = []
    seen: set[str] = set()

    def add_token(value: str) -> None:
        lexeme = value.lower()
        if lexeme and lexeme not in seen:
            seen.add(lexeme)
            ordered.append(lexeme)

    # 查询词数有限：先收锚点，再收正文中的标识符，最后才收普通正文词。
    # 注意：to_tsquery('simple', ...) 不允许带连字符/点号等标点，仅下划线全字母数字标识符保留整词，
    # 其余复合标识符（如 Orion-VPN、FIN-2026-09）拆成安全词元与子词。
    anchors = [str(anchor).strip() for anchor in (extra_anchors or []) if str(anchor).strip()]
    for source in [*anchors, stripped]:
        for ident in _IDENTIFIER_RE.findall(source):
            if "_" in ident and re.fullmatch(r"[0-9A-Za-z_]+", ident):
                add_token(ident)
            for piece in _TOKEN_RE.findall(ident):
                add_token(piece)
            for sub in _expand_identifier_subtokens(ident):
                add_token(sub)
        for token in query_tokens(source):
            add_token(token)

    filtered = [token for token in ordered if token not in _LEXICAL_STOPWORDS]
    return filtered or ordered


def build_chunk_tsvector_expr(
    *,
    filename: str,
    heading_path: str,
    content: str,
    aliases: str = "",
    contextual_text: str = "",
    mode: str = "legacy_contextual",
):
    """构建 Chunk.fts_vector 的 PostgreSQL TSVECTOR 表达式。

    - ``legacy_contextual``: 沿用旧行为，索引整段 contextual_text（含 320 字文档摘录）。
    - ``weighted_clean``: 剥离共享文档摘录，按文件名/标题(A)、片段正文(B)、
      可选口语别名(C) 分权构建，避免文档头部高频词污染全篇片段排序（R-101）。
    """
    if mode != "weighted_clean":
        source_text = contextual_text or content or ""
        return func.to_tsvector("simple", segment(source_text))

    title_seg = segment(f"{filename} {heading_path}".strip())
    body_seg = segment(content or "")
    alias_seg = segment(aliases or "")

    parts = []
    if title_seg:
        parts.append(
            func.setweight(func.to_tsvector("simple", title_seg), literal_column("'A'::\"char\""))
        )
    if body_seg:
        parts.append(
            func.setweight(func.to_tsvector("simple", body_seg), literal_column("'B'::\"char\""))
        )
    if alias_seg:
        parts.append(
            func.setweight(func.to_tsvector("simple", alias_seg), literal_column("'C'::\"char\""))
        )
    if not parts:
        return func.to_tsvector("simple", "").cast(TSVECTOR)
    expr = parts[0]
    for part in parts[1:]:
        expr = expr.op("||")(part)
    return expr


def warmup() -> None:
    """预加载 jieba 词典,避免首次请求时的初始化卡顿。无依赖时静默跳过。"""
    jieba = _try_import_jieba()
    if jieba is None:
        return
    jieba.initialize()
