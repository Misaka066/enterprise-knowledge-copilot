"""P1-3 Reranker 单测:Dev 确定性重排、registry 分发、API /rerank 还原、pipeline 排序。"""
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from app.providers import openai_compatible
from app.providers.base import RerankProvider
from app.providers.dev import DevRerank
from app.providers.openai_compatible import OpenAICompatibleRerank
from app.providers.registry import get_reranker
from app.observability.budget import BudgetedReranker
from app.retrieval.rerank import rerank_candidates
from app.retrieval.vector_search import Candidate

try:
    import jieba  # noqa: F401

    _HAS_JIEBA = True
except ImportError:
    _HAS_JIEBA = False


def _candidate(content: str) -> Candidate:
    return Candidate(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=0,
        content=content,
        heading_path="H",
        page_from=1,
        page_to=1,
        score=0.5,
    )


class _FakeResp:
    headers = {"content-type": "application/json"}
    text = "{}"

    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class _FakeClient:
    def __init__(self, data):
        self._data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, headers=None, json=None):
        return _FakeResp(self._data)


class DevRerankTest(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(_HAS_JIEBA, "jieba 未安装")
    async def test_scores_align_to_docs_and_reward_overlap(self):
        reranker = DevRerank(dim=64)
        scores = await reranker.rerank(
            "差旅报销期限", ["差旅报销申请的期限是7天", "酒店住宿标准每晚600元"]
        )
        self.assertEqual(2, len(scores))
        self.assertGreater(scores[0], scores[1])  # 与 query 词重叠更多者得分更高

    async def test_empty_docs(self):
        self.assertEqual([], await DevRerank(dim=64).rerank("q", []))


class GetRerankerTest(unittest.TestCase):
    def test_none_provider_returns_none(self):
        self.assertIsNone(get_reranker({"rerank_provider": "none"}))

    def test_dev_provider_returns_dev_reranker(self):
        reranker = get_reranker({"rerank_provider": "dev", "embedding_dim": 64})
        self.assertIsInstance(reranker, DevRerank)
        self.assertIsInstance(reranker, RerankProvider)

    def test_api_provider_returns_openai_compatible(self):
        reranker = get_reranker(
            {
                "rerank_provider": "api",
                "rerank_base_url": "http://gw/v1",
                "rerank_api_key": "k",
                "rerank_model": "bge-reranker-v2-m3",
                "provider_resilience_enabled": False,
            }
        )
        self.assertIsInstance(reranker, BudgetedReranker)
        self.assertIsInstance(reranker.delegate, OpenAICompatibleRerank)
        self.assertEqual("http://gw/v1", reranker.delegate.base_url)


class OpenAICompatibleRerankTest(unittest.IsolatedAsyncioTestCase):
    async def test_dashscope_uses_native_payload_and_restores_all_scores(self):
        observed = {}

        class Client(_FakeClient):
            async def post(self, url, headers=None, json=None):
                observed.update(url=url, payload=json)
                return await super().post(url, headers=headers, json=json)

        reranker = OpenAICompatibleRerank(
            "https://dashscope.aliyuncs.com/compatible-mode/v1", "synthetic-key",
            "qwen3.7-text-rerank",
        )
        data = {"output": {"results": [
            {"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.2},
        ]}}
        with patch.object(openai_compatible.httpx, "AsyncClient", lambda **kwargs: Client(data)):
            self.assertEqual([0.2, 0.9], await reranker.rerank("question", ["a", "b"]))
        self.assertEqual(
            "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
            observed["url"],
        )
        self.assertEqual({"query": "question", "documents": ["a", "b"]},
                         observed["payload"]["input"])
        self.assertEqual(2, observed["payload"]["parameters"]["top_n"])
        self.assertEqual(
            "https://gateway.example/api/v1/services/rerank/text-rerank/text-rerank",
            openai_compatible.dashscope_rerank_endpoint(
                "https://gateway.example/compatible-mode/v1", "qwen3.7-text-rerank"
            ),
        )
        self.assertIsNone(openai_compatible.dashscope_rerank_endpoint(
            "http://gateway.example/compatible-mode/v1", "qwen3.7-text-rerank"
        ))
        self.assertIsNone(openai_compatible.dashscope_rerank_endpoint(
            "https://gateway.example/compatible-mode/v1", "bge-reranker-v2-m3"
        ))
        self.assertIsNone(openai_compatible.dashscope_rerank_endpoint(
            "https://dashscope.aliyuncs.com.unrelated.example/v1", "qwen3.7-text-rerank"
        ))

    async def test_native_missing_or_duplicate_scores_are_not_a_successful_rerank(self):
        reranker = OpenAICompatibleRerank(
            "https://dashscope.aliyuncs.com/compatible-mode/v1", "synthetic-key",
            "qwen3.7-text-rerank",
        )
        for data in ({}, {"output": {"results": [
            {"index": 0, "relevance_score": 0.2}, {"index": 0, "relevance_score": 0.9},
        ]}}):
            with self.subTest(data=data), patch.object(
                openai_compatible.httpx, "AsyncClient", lambda **kwargs: _FakeClient(data)
            ):
                with self.assertRaises(ValueError):
                    await reranker.rerank("question", ["a", "b"])

    async def test_dashscope_budget_counts_the_query_for_each_document(self):
        gateway = AsyncMock()
        gateway.invoke.return_value = [0.2, 0.9]
        reranker = BudgetedReranker(
            AsyncMock(), runtime_settings={
                "rerank_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            }, provider="openai", model="qwen3.7-text-rerank", gateway=gateway,
        )
        self.assertEqual([0.2, 0.9], await reranker.rerank("question", ["a", "b"]))
        self.assertEqual(
            {"documents": [{"query": "question", "document": "a"},
                           {"query": "question", "document": "b"}]},
            gateway.invoke.call_args.kwargs["payload"],
        )

    async def test_restores_scores_by_index(self):
        # 响应按分数降序返回,需按 index 还原回 docs 原序。
        data = {
            "results": [
                {"index": 2, "relevance_score": 0.9},
                {"index": 0, "relevance_score": 0.1},
                {"index": 1, "relevance_score": 0.5},
            ]
        }
        reranker = OpenAICompatibleRerank("http://gw/v1", "k", "m")
        with patch.object(
            openai_compatible.httpx, "AsyncClient", lambda *a, **k: _FakeClient(data)
        ):
            scores = await reranker.rerank("q", ["a", "b", "c"])
        self.assertEqual([0.1, 0.5, 0.9], scores)


class RerankCandidatesTest(unittest.IsolatedAsyncioTestCase):
    async def test_experiment_strict_mode_rejects_fallback_but_default_remains_available(self):
        candidates = [_candidate("a")]
        reranker = AsyncMock()
        reranker.rerank.side_effect = RuntimeError("synthetic rerank failure")
        with patch("app.retrieval.rerank.get_reranker", return_value=reranker):
            self.assertEqual(candidates, await rerank_candidates("q", candidates, top_k=1))
            with self.assertRaisesRegex(RuntimeError, "synthetic rerank failure"):
                await rerank_candidates("q", candidates, top_k=1, strict=True)
            reranker.rerank.side_effect = None
            reranker.rerank.return_value = []
            with self.assertRaisesRegex(ValueError, "invalid_rerank_response"):
                await rerank_candidates("q", candidates, top_k=1, strict=True)

    @unittest.skipUnless(_HAS_JIEBA, "jieba 未安装")
    async def test_reorders_candidates_with_dev_reranker(self):
        candidates = [
            _candidate("酒店住宿标准每晚600元"),
            _candidate("差旅报销申请的期限是7天"),
        ]
        runtime_settings = {"rerank_provider": "dev", "embedding_dim": 64}
        out = await rerank_candidates(
            "差旅报销期限", candidates, top_k=2, runtime_settings=runtime_settings
        )
        self.assertEqual("差旅报销申请的期限是7天", out[0].content)  # 重排后更相关者居首
        self.assertGreater(out[0].rerank_score, out[1].rerank_score)

    async def test_no_reranker_keeps_order_and_truncates(self):
        candidates = [_candidate("a"), _candidate("b"), _candidate("c")]
        out = await rerank_candidates(
            "q", candidates, top_k=2, runtime_settings={"rerank_provider": "none"}
        )
        self.assertEqual(["a", "b"], [c.content for c in out])


if __name__ == "__main__":
    unittest.main()
