"""P0-1 中文分词检索单测。

覆盖两层:
1. segmentation 纯函数 —— 中文整句被切成可部分匹配的 token(本修复的核心)。
2. keyword_search 查询构造 —— 切词 OR 查询优先,空命中回退 websearch。

segment 依赖 jieba(已声明为依赖);无 jieba 环境下相关断言自动跳过。
"""
import unittest
import uuid
from types import SimpleNamespace

from app.retrieval import keyword_search as ks
from app.retrieval.segmentation import query_tokens, segment

try:
    import jieba  # noqa: F401

    _HAS_JIEBA = True
except ImportError:
    _HAS_JIEBA = False


class FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class FakeKeywordSession:
    """每次 execute 依次弹出预置结果,记录所有 statement 以便断言。"""

    def __init__(self, results):
        self.results = list(results)
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        rows = self.results.pop(0) if self.results else []
        return FakeResult(rows)


def _fake_chunk():
    return SimpleNamespace(
        id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=0,
        content="员工应在行程结束后7天内提交报销申请。",
        heading_path="差旅报销",
        page_from=1,
        page_to=1,
        block_type="text",
        asset_id=None,
        source_ref="",
        parser_name="native",
        parse_confidence=1.0,
        bbox=None,
    )


class SegmentationTest(unittest.TestCase):
    @unittest.skipUnless(_HAS_JIEBA, "jieba 未安装")
    def test_long_chinese_sentence_split_into_tokens(self):
        tokens = segment("差旅报销制度说明").split()
        # 关键:整句不再是单个 token,且 报销 可作为独立 lexeme 被部分查询命中。
        self.assertGreater(len(tokens), 1)
        self.assertIn("报销", tokens)

    @unittest.skipUnless(_HAS_JIEBA, "jieba 未安装")
    def test_query_tokens_extracts_partial_term(self):
        tokens = query_tokens("报销的期限是多久")
        self.assertIn("报销", tokens)

    def test_query_tokens_strips_tsquery_operators(self):
        # 标点/保留字符必须被剔除,否则拼进 to_tsquery 会语法报错。
        tokens = query_tokens("a & b | c (d)!")
        self.assertEqual(tokens, ["a", "b", "c", "d"])

    def test_query_tokens_lowercases_and_dedupes(self):
        self.assertEqual(query_tokens("Policy policy POLICY"), ["policy"])

    def test_query_tokens_pure_punctuation_is_empty(self):
        # 纯标点 → 无 token → keyword_search 应回退 websearch。
        self.assertEqual(query_tokens("！？，。"), [])

    def test_segment_empty_returns_empty(self):
        self.assertEqual(segment("   "), "")


class KeywordSearchQueryTest(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(_HAS_JIEBA, "jieba 未安装")
    async def test_segmented_to_tsquery_used_first(self):
        db = FakeKeywordSession(results=[[(_fake_chunk(), 0.8)]])
        candidates = await ks.keyword_search(db, "报销期限", kb_ids=None, top_k=5)

        self.assertEqual(1, len(candidates))
        self.assertEqual(1, len(db.statements))  # 命中即返回,不触发回退
        sql = str(db.statements[0])
        self.assertIn("to_tsquery", sql)
        self.assertNotIn("websearch_to_tsquery", sql)

    @unittest.skipUnless(_HAS_JIEBA, "jieba 未安装")
    async def test_falls_back_to_websearch_when_segmented_empty(self):
        # 第一条(切词 to_tsquery)无命中 → 第二条走 websearch_to_tsquery。
        db = FakeKeywordSession(results=[[], [(_fake_chunk(), 0.5)]])
        candidates = await ks.keyword_search(db, "报销期限", kb_ids=None, top_k=5)

        self.assertEqual(1, len(candidates))
        self.assertEqual(2, len(db.statements))
        self.assertIn("to_tsquery", str(db.statements[0]))
        self.assertIn("websearch_to_tsquery", str(db.statements[1]))

    async def test_pure_punctuation_query_uses_websearch_only(self):
        db = FakeKeywordSession(results=[[]])
        await ks.keyword_search(db, "！？。", kb_ids=None, top_k=5)
        # 无切词 token → 直接 websearch,只发一条语句。
        self.assertEqual(1, len(db.statements))
        self.assertIn("websearch_to_tsquery", str(db.statements[0]))

    async def test_empty_kb_ids_short_circuits(self):
        db = FakeKeywordSession(results=[])
        self.assertEqual([], await ks.keyword_search(db, "报销", kb_ids=[], top_k=5))
        self.assertEqual(0, len(db.statements))


if __name__ == "__main__":
    unittest.main()
