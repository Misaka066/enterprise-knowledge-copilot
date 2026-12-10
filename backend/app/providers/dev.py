"""本地开发/验收用 Provider。

该实现不访问网络,用于没有 OpenAI key / Ollama 服务时跑通端到端流程。
不要把它当作真实模型质量评估依据。
"""
from collections.abc import AsyncIterator
import hashlib
import json
import math
import re

from app.config import settings
from app.providers.base import LLMResult
from app.retrieval.segmentation import segment

_TOKEN_RE = re.compile(r"[\w]+|[\u4e00-\u9fff]")
_FIRST_CONTEXT_RE = re.compile(r"\[1\].*?内容:\s*(.+?)(?:\n\n\[\d+\]|\Z)", re.DOTALL)
_CONTEXT_BLOCK_RE = re.compile(
    r"(?ms)^\[(\d+)\]\n.*?\n内容:\s*(.+?)(?=\n\n\[\d+\]\n|\n\n用户问题:|\Z)"
)
_SENTENCE_RE = re.compile(r"(.+?[。！？!?；;])")
_QUESTION_STOPWORDS = frozenset(
    {
        "什么",
        "干什么",
        "怎么",
        "如何",
        "为何",
        "为什么",
        "多少",
        "多久",
        "哪些",
        "可以",
        "能",
        "需要",
        "满足",
        "处理",
        "排查",
        "应该",
        "公司",
        "我用",
        "我能",
        "是否",
    }
)
_DEFINITION_MARKERS = ("是什么", "做什么", "干什么", "用途", "作用")
_DEFINITION_ANSWER_MARKERS = ("通过", "用于", "可以", "能够", "作用是")
_TROUBLESHOOT_MARKERS = ("失败", "无法", "故障", "排查", "错误")
_TROUBLESHOOT_ANSWER_MARKERS = (
    "确认",
    "检查",
    "重新启动",
    "重试",
    "记录",
    "错误提示",
)


def _tokens(text: str) -> list[str]:
    return [item.lower() for item in _TOKEN_RE.findall(text)]


def _question_terms(text: str) -> set[str]:
    return {
        token.lower()
        for token in segment(text).split()
        if token.strip()
        and token not in _QUESTION_STOPWORDS
        and (
            len(token.strip()) >= 2
            or (token.isascii() and any(character.isalnum() for character in token))
        )
    }


def _intent_score(question: str, sentence: str) -> int:
    if any(marker in question for marker in _DEFINITION_MARKERS):
        if any(marker in sentence for marker in _DEFINITION_ANSWER_MARKERS):
            return 3
        if "是" in sentence and "不是" not in sentence:
            return 1
    if any(marker in question for marker in _TROUBLESHOOT_MARKERS):
        if re.search(r"(?:无法连接|连接失败|故障|错误提示|报错)", sentence) and any(
            marker in sentence for marker in _TROUBLESHOOT_ANSWER_MARKERS
        ):
            return 3
    return 0


def _answers_question(question: str, answer: str) -> bool:
    question_terms = _question_terms(question)
    answer_terms = set(segment(answer).lower().split())
    if question_terms:
        covered = len(question_terms & answer_terms) / len(question_terms)
        if covered < 0.6:
            return False
    if any(marker in question for marker in _DEFINITION_MARKERS):
        return any(marker in answer for marker in _DEFINITION_ANSWER_MARKERS)
    if any(marker in question for marker in ("多久", "多长", "响应时间")):
        return bool(re.search(r"\d+\s*个?\s*(?:分钟|小时|天|工作日|自然日)", answer))
    if any(marker in question for marker in _TROUBLESHOOT_MARKERS):
        return any(marker in answer for marker in _TROUBLESHOOT_ANSWER_MARKERS)
    return True


class DevEmbedding:
    def __init__(self, dim: int | None = None):
        self.dim = dim or settings.embedding_dim

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(text) for text in texts]

    def _embed_one(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        tokens = _tokens(text) or [text]
        for token in tokens:
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=16).digest()
            index = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            weight = 1.0 + digest[5] / 255
            vector[index] += sign * weight

        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0:
            return vector
        return [value / norm for value in vector]


class DevRerank:
    """确定性重排器:复用 DevEmbedding 对 query/doc 求 cosine 作为相关性分数。

    DevEmbedding 的 `\\w+` 会把整段中文当成单个 token(两段不同中文重叠为 0),
    故先用 segment() 切词再嵌入,使中文也能体现词级重叠。输出已归一化,点积即
    cosine。无网络、可复现,供无 key 测试与 CI。
    """

    def __init__(self, dim: int | None = None):
        self._embedding = DevEmbedding(dim=dim)

    async def rerank(self, query: str, docs: list[str]) -> list[float]:
        if not docs:
            return []
        texts = [segment(query)] + [segment(doc) for doc in docs]
        vectors = await self._embedding.embed(texts)
        query_vec = vectors[0]
        return [
            sum(q * d for q, d in zip(query_vec, doc_vec)) for doc_vec in vectors[1:]
        ]


class DevLLM:
    def __init__(self, model: str = "dev-llm"):
        self.model = model

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        content = self._answer(messages)
        return LLMResult(content=content, raw={"provider": "dev", "model": self.model})

    async def stream(self, messages: list[dict], **kwargs) -> AsyncIterator[str]:
        content = self._answer(messages)
        for start in range(0, len(content), 12):
            yield content[start : start + 12]

    def _answer(self, messages: list[dict]) -> str:
        system_content = "\n".join(
            str(message.get("content", ""))
            for message in messages
            if message.get("role") == "system"
        )
        user_content = ""
        for message in reversed(messages):
            if message.get("role") == "user":
                user_content = str(message.get("content", ""))
                break

        if "企业 IT 服务台任务规划器" in system_content:
            # Offline fixture output uses the same validated plan shape. Only
            # the current request may select a write, never appended context.
            from app.agent.planner import parse_agent_plan

            question = user_content.rsplit("当前请求:\n", 1)[-1]
            return parse_agent_plan("", question=question).model_dump_json()

        if "答案校验器" in system_content or "答案批量核验器" in system_content:
            return self._verify_answer(user_content)
        if "评测打分器" in system_content:
            if "semantic_refusal" in system_content:
                return self._eval_assessment(user_content)
            return self._eval_score(user_content)
        if "查询改写器" in system_content:
            return self._rewrite_query(user_content)
        if "知识图谱抽取器" in system_content:
            return self._extract_graph(user_content)
        if "摄入上下文生成器" in system_content:
            return self._contextualize_chunk(user_content)
        if "企业知识助手的意图路由器" in system_content:
            return self._route_assistant_turn(user_content)

        if "[1]" not in user_content:
            return "未在知识库中找到充分依据，无法基于知识库回答。"

        evidence_sentences = self._best_evidence_sentences(user_content)
        if evidence_sentences:
            return "\n".join(
                f"{sentence.rstrip('。！？!?；;')} [{citation}]。"
                for sentence, citation in evidence_sentences
            )
        return "未在知识库中找到充分依据，无法基于知识库回答。"

    def _route_assistant_turn(self, user_content: str) -> str:
        """Offline fixture for the same schema expected from a real router model.

        The production path always invokes its selected generation model. This
        branch only lets the dependency-free ``dev`` provider exercise the JSON
        contract in local demos and CI.
        """
        text = user_content.strip()
        lower = text.lower()
        negated = any(marker in text for marker in ("不要创建", "不用创建", "无需创建", "别创建")) or (
            "don't" in lower and "ticket" in lower
        )
        write = any(marker in text for marker in ("创建", "新建", "提交", "报障", "报修", "更新", "关闭", "指派")) and (
            "工单" in text or "ticket" in lower or "incident" in lower or "报障" in text or "报修" in text
        )
        lookup = (
            any(marker in text for marker in ("查询", "查看", "进度", "状态"))
            and ("工单" in text or "ticket" in lower or "incident" in lower)
        ) or bool(re.search(r"\b[A-Z][A-Z0-9]{1,15}-\d{1,12}\b", text))
        ambiguous = any(marker in text for marker in ("帮我处理", "帮我解决", "请处理", "请解决"))
        if negated:
            payload = {
                "route": "answer",
                "task_kind": "none",
                "ambiguity": "none",
                "confidence": 0.98,
                "reason_code": "information_request",
            }
        elif write:
            payload = {
                "route": "task",
                "task_kind": "ticket_write",
                "ambiguity": "none",
                "confidence": 0.96,
                "reason_code": "ticket_write",
            }
        elif lookup:
            payload = {
                "route": "task",
                "task_kind": "ticket_lookup",
                "ambiguity": "none",
                "confidence": 0.91,
                "reason_code": "ticket_lookup",
            }
        elif ambiguous:
            payload = {
                "route": "clarify",
                "task_kind": "none",
                "ambiguity": "action_or_advice",
                "confidence": 0.45,
                "reason_code": "ambiguous_action",
            }
        else:
            payload = {
                "route": "answer",
                "task_kind": "none",
                "ambiguity": "none",
                "confidence": 0.9,
                "reason_code": "information_request",
            }
        return json.dumps(payload, ensure_ascii=False)

    def _first_evidence_sentence(self, user_content: str) -> str:
        match = _FIRST_CONTEXT_RE.search(user_content)
        if match is None:
            return ""
        content = re.sub(r"\s+", " ", match.group(1)).strip()
        sentence = _SENTENCE_RE.match(content)
        if sentence is not None:
            return sentence.group(1).strip()
        return content[:160].strip()

    def _best_evidence_sentence(self, user_content: str) -> tuple[str, int]:
        matches = self._best_evidence_sentences(user_content, limit=1)
        return matches[0] if matches else ("", 1)

    def _best_evidence_sentences(
        self, user_content: str, *, limit: int = 2
    ) -> list[tuple[str, int]]:
        """Pick answerable, question-relevant sentences for local Demo output.

        The dev provider is intentionally offline, but returning the first
        retrieved chunk for every non-empty result teaches the wrong RAG
        behavior. Require meaningful question-term coverage, prefer sentences
        that match the requested answer shape, and refuse when evidence cannot
        cover the question.
        """
        question = user_content.rsplit("用户问题:", 1)[-1].strip()
        terms = _question_terms(question)
        candidates: list[tuple[int, float, int, str, int, int]] = []
        for raw_number, raw_content in _CONTEXT_BLOCK_RE.findall(user_content):
            number = int(raw_number)
            content = re.sub(r"\s+", " ", raw_content).strip()
            sentences = [match.group(1).strip() for match in _SENTENCE_RE.finditer(content)]
            if not sentences and content:
                sentences = [content[:160].strip()]
            for sentence_index, sentence in enumerate(sentences):
                sentence_terms = {token.lower() for token in segment(sentence).split() if token.strip()}
                overlap = len(terms & sentence_terms)
                coverage = overlap / len(terms) if terms else 0.0
                if overlap <= 0 or coverage < 0.6:
                    continue
                intent = _intent_score(question, sentence)
                candidates.append(
                    (overlap + intent, coverage, overlap, sentence, number, sentence_index)
                )
        if not candidates:
            return []
        ranked = sorted(
            candidates,
            key=lambda item: (-item[0], -item[1], -item[2], item[4], item[5]),
        )
        selected: list[tuple[str, int]] = []
        seen: set[str] = set()
        best_score = ranked[0][0]
        for score, _, _, sentence, number, _ in ranked:
            if score < best_score:
                break
            normalized = sentence.casefold()
            if normalized in seen:
                continue
            seen.add(normalized)
            selected.append((sentence, number))
            if len(selected) >= limit:
                break
        return selected

    def _verify_answer(self, user_content: str) -> str:
        claims: list[dict] = []
        evidence = ""
        question = ""
        answer = ""
        if "用户问题:" in user_content and "回答:" in user_content:
            question = user_content.split("用户问题:", 1)[1].split("回答:", 1)[0].strip()
            answer = user_content.split("回答:", 1)[1].split("待核验断言:", 1)[0].strip()
        if "待核验断言:" in user_content and "候选证据:" in user_content:
            raw_claims = user_content.split("待核验断言:", 1)[1].split(
                "候选证据:", 1
            )[0].strip()
            try:
                parsed = json.loads(raw_claims)
                if isinstance(parsed, list):
                    claims = [row for row in parsed if isinstance(row, dict)]
            except json.JSONDecodeError:
                claims = []
            evidence = user_content.split("候选证据:", 1)[1]

        evidence_tokens = set(_tokens(evidence))
        verdicts: list[dict] = []
        for position, claim in enumerate(claims, start=1):
            text = str(claim.get("text", ""))
            claim_tokens = set(_tokens(text))
            overlap = (
                len(claim_tokens & evidence_tokens) / len(claim_tokens)
                if claim_tokens and evidence_tokens
                else 0.0
            )
            if overlap >= 0.55:
                status = "supported"
                reason = "claim terms are grounded in evidence"
            elif overlap >= 0.25:
                status = "partial"
                reason = "only part of the claim is grounded in evidence"
            else:
                status = "unsupported"
                reason = "claim terms are not grounded in evidence"
            verdicts.append(
                {
                    "index": int(claim.get("index", position)),
                    "status": status,
                    "reason": reason,
                }
            )

        grounded = bool(verdicts) and all(
            row["status"] == "supported" for row in verdicts
        )
        responsive = _answers_question(question, answer)
        supported = grounded and responsive
        coverage = "complete" if supported else ("partial" if verdicts else "not_answered")
        return json.dumps(
            {
                "coverage": coverage,
                "missing_questions": [] if supported else ([question] if question else []),
                "claims": verdicts,
            },
            ensure_ascii=False,
        )

    def _rewrite_query(self, user_content: str) -> str:
        # 确定性:返回末轮用户问题原文(供 CI)。真实改写需接入真实 LLM provider。
        marker = "最新问题:"
        idx = user_content.rfind(marker)
        if idx != -1:
            return user_content[idx + len(marker):].strip()
        lines = [line.strip() for line in user_content.splitlines() if line.strip()]
        return lines[-1] if lines else ""

    def _extract_graph(self, user_content: str) -> str:
        # 确定性图谱抽取(供 CI):取分词后前若干个多字 token 为实体,相邻实体串成关系链。
        text = user_content.split("文本:", 1)[1] if "文本:" in user_content else user_content
        tokens: list[str] = []
        for token in segment(text).split():
            if len(token) >= 2 and token not in tokens:
                tokens.append(token)
            if len(tokens) >= 5:
                break
        entities = [{"name": token, "type": "概念"} for token in tokens]
        relations = [
            {"source": tokens[i], "target": tokens[i + 1], "type": "相关"}
            for i in range(len(tokens) - 1)
        ]
        return json.dumps({"entities": entities, "relations": relations}, ensure_ascii=False)

    def _eval_assessment(self, user_content: str) -> str:
        """Deterministic protocol fixture, not the real semantic judge."""
        def field(label):
            match = re.search(rf"{label}:(.*?)(?:\n|$)", user_content)
            return match.group(1).strip() if match else ""
        question, answer = field("问题"), field("候选回答")
        reference = field("参考答案") or field("标准答案")
        declined = bool(re.search(r"无法|不能提供|未.*找到|没有.*信息|不对外提供", answer))
        asks_availability = bool(re.search(r"能否|是否|可以.*公开", question))
        provided_phone = bool(re.search(r"(?<!\d)1\d{10}(?!\d)", answer))
        semantic_refusal = declined and not asks_availability and not provided_phone
        correctness = json.loads(self._eval_score(user_content))["verdict"]
        return json.dumps({"correctness": correctness if reference and reference != "None" else None,
                           "semantic_refusal": semantic_refusal})

    def _eval_score(self, user_content: str) -> str:
        # 确定性打分:待判定 vs 证据/问题 的 token 重叠系数 >= 0.5 即判 true。
        match = re.search(r"待判定:(.*?)\n(?:证据|问题):(.*)", user_content, re.DOTALL)
        target = match.group(1).strip() if match else ""
        evidence = match.group(2).strip() if match else ""
        target_tokens = set(segment(target).split())
        evidence_tokens = set(segment(evidence).split())
        if not target_tokens or not evidence_tokens:
            return json.dumps({"verdict": False})
        overlap = len(target_tokens & evidence_tokens) / min(
            len(target_tokens), len(evidence_tokens)
        )
        return json.dumps({"verdict": overlap >= 0.5})

    def _contextualize_chunk(self, user_content: str) -> str:
        heading = ""
        content = ""
        for line in user_content.splitlines():
            if line.startswith("标题路径:"):
                heading = line.split(":", 1)[1].strip()
            elif line.startswith("片段内容:"):
                content = line.split(":", 1)[1].strip()

        sentence = self._first_sentence(content)
        if heading and heading != "-":
            return f"该片段属于{heading},说明{sentence}"
        return f"该片段说明{sentence}"

    def _first_sentence(self, content: str) -> str:
        compact = re.sub(r"\s+", " ", content).strip()
        sentence = _SENTENCE_RE.match(compact)
        if sentence is not None:
            return sentence.group(1).strip().rstrip("。！？!?；;")
        return compact[:120].strip().rstrip("。！？!?；;")


class DevOcr:
    async def extract_text(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        name = filename or "image"
        return LLMResult(
            content=f"OCR占位文本: 图片文件 {name}",
            raw={"provider": "dev", "bytes": len(image_bytes)},
        )


class DevVision:
    async def describe_image(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        name = filename or "image"
        return LLMResult(
            content=f"图片描述: {name} 是上传的图片资产,需要真实视觉模型才能提取细节。",
            raw={"provider": "dev", "bytes": len(image_bytes)},
        )
