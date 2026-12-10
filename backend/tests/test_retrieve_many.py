from contextlib import asynccontextmanager
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.exc import OperationalError

from app.providers.resilience import RetryPolicy, retry_read_async
from app.retrieval.coverage import prioritize_query_coverage, ranked_for_query
from app.retrieval.pipeline import retrieve_many
from app.retrieval.vector_search import Candidate


def _candidate(content: str) -> Candidate:
    return Candidate(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=0,
        content=content,
        heading_path="",
        page_from=0,
        page_to=0,
        score=0.9,
        vector_score=0.9,
    )


class _Embedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        return [[float(index), 1.0] for index, _ in enumerate(texts)]


class _Reranker:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []

    async def rerank(self, query: str, docs: list[str]) -> list[float]:
        self.calls.append((query, docs))
        return [float(index) for index in range(len(docs), 0, -1)]


class RetrieveManyTest(unittest.IsolatedAsyncioTestCase):
    async def test_retries_candidate_reads_with_fresh_sessions_without_repeating_embedding(self) -> None:
        candidate = _candidate("recovered")
        embedder = _Embedder()
        sessions: list[SimpleNamespace] = []
        runtime = {
            "vector_top_k": 30,
            "keyword_top_k": 30,
            "rrf_k": 60,
            "rerank_top_k": 8,
        }

        @asynccontextmanager
        async def fresh_read_session(_db):
            session = SimpleNamespace(attempt=len(sessions) + 1)
            sessions.append(session)
            yield session

        async def retry_without_delay(operation):
            async def no_sleep(_seconds: float) -> None:
                return None

            return await retry_read_async(
                operation,
                policy=RetryPolicy(attempts=2, base_seconds=0.0, max_seconds=0.0),
                sleep=no_sleep,
            )

        vector_search = AsyncMock(
            side_effect=[
                OperationalError("SELECT", {}, RuntimeError("connection lost")),
                [candidate],
            ]
        )
        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=embedder),
            patch("app.retrieval.pipeline.isolated_read_session", new=fresh_read_session),
            patch("app.retrieval.pipeline.retry_read_async", new=retry_without_delay),
            patch("app.retrieval.pipeline.vector_search", new=vector_search),
            patch("app.retrieval.pipeline.keyword_search", new=AsyncMock(return_value=[])),
            patch("app.retrieval.rerank.get_reranker", return_value=None),
        ):
            result = await retrieve_many(
                SimpleNamespace(),
                ["recoverable read"],
                [uuid.uuid4()],
                runtime_settings=runtime,
            )

        self.assertEqual([candidate.chunk_id], [item.chunk_id for item in result])
        self.assertEqual([["recoverable read"]], embedder.calls)
        self.assertEqual(2, vector_search.await_count)
        self.assertEqual([1, 2], [session.attempt for session in sessions])

    async def test_batches_query_embeddings_and_reranks_the_merged_pool_once(self) -> None:
        first, second = _candidate("first"), _candidate("second")
        embedder = _Embedder()
        reranker = _Reranker()
        runtime = {
            "vector_top_k": 30,
            "keyword_top_k": 30,
            "rrf_k": 60,
            "rerank_top_k": 8,
        }

        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=embedder),
            patch(
                "app.retrieval.pipeline.vector_search",
                new=AsyncMock(side_effect=[[first], [second]]),
            ),
            patch(
                "app.retrieval.pipeline.keyword_search",
                new=AsyncMock(side_effect=[[], []]),
            ),
            patch("app.retrieval.rerank.get_reranker", return_value=reranker),
        ):
            result = await retrieve_many(
                SimpleNamespace(),
                ["first query", "second query"],
                [uuid.uuid4()],
                query_for_rerank="original question",
                runtime_settings=runtime,
            )

        self.assertEqual([["first query", "second query"]], embedder.calls)
        self.assertEqual(1, len(reranker.calls))
        self.assertEqual("original question", reranker.calls[0][0])
        self.assertEqual({first.chunk_id, second.chunk_id}, {item.chunk_id for item in result})

    async def test_without_reranker_preserves_distinct_evidence_for_each_query(self) -> None:
        shared = _candidate("shared common terms")
        first_only = _candidate("first facet evidence")
        second_only = _candidate("second facet evidence")
        embedder = _Embedder()
        runtime = {
            "vector_top_k": 30,
            "keyword_top_k": 30,
            "rrf_k": 60,
            "rerank_top_k": 3,
        }

        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=embedder),
            patch(
                "app.retrieval.pipeline.vector_search",
                new=AsyncMock(
                    side_effect=[
                        [shared, first_only],
                        [shared, second_only],
                    ]
                ),
            ),
            patch(
                "app.retrieval.pipeline.keyword_search",
                new=AsyncMock(side_effect=[[], []]),
            ),
            patch("app.retrieval.rerank.get_reranker", return_value=None),
        ):
            result = await retrieve_many(
                SimpleNamespace(),
                ["first facet", "second facet"],
                [uuid.uuid4()],
                runtime_settings=runtime,
            )

        self.assertEqual(3, len(result))
        self.assertEqual(
            {shared.chunk_id, first_only.chunk_id, second_only.chunk_id},
            {item.chunk_id for item in result},
        )

    async def test_preserves_query_representatives_after_global_rerank(self) -> None:
        first, alternate, second = (
            _candidate("first evidence"),
            _candidate("first alternate"),
            _candidate("second evidence"),
        )
        embedder = _Embedder()
        scores = {first.content: 3.0, alternate.content: 2.0, second.content: 1.0}
        reranker = SimpleNamespace(
            rerank=AsyncMock(side_effect=lambda query, docs: [scores[doc] for doc in docs])
        )
        runtime = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60, "rerank_top_k": 2}
        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=embedder),
            patch(
                "app.retrieval.pipeline.vector_search",
                new=AsyncMock(side_effect=[[first, alternate], [second]]),
            ),
            patch("app.retrieval.pipeline.keyword_search", new=AsyncMock(return_value=[])),
            patch("app.retrieval.rerank.get_reranker", return_value=reranker),
        ):
            result = await retrieve_many(
                SimpleNamespace(), [" first facet ", "second facet", "first facet", " "],
                [uuid.uuid4()], query_for_rerank="whole question", runtime_settings=runtime,
            )

        self.assertEqual([first.chunk_id, second.chunk_id], [row.chunk_id for row in result])
        self.assertEqual({"first facet": 1}, result[0].query_ranks)
        self.assertEqual({"second facet": 1}, result[1].query_ranks)
        self.assertEqual([["first facet", "second facet"]], embedder.calls)
        reranker.rerank.assert_awaited_once()
        self.assertEqual("whole question", reranker.rerank.await_args.args[0])

    async def test_shared_head_keeps_distinct_representatives_with_rerank_and_degradation(self) -> None:
        shared = _candidate("shared evidence")
        first_only, second_only = _candidate("first only"), _candidate("second only")
        scores = {shared.content: 3.0, first_only.content: 2.0, second_only.content: 1.0}
        runtime = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60, "rerank_top_k": 2}
        for mode in ("remote", "none", "degraded"):
            with self.subTest(mode=mode):
                embedder = _Embedder()
                reranker = None if mode == "none" else SimpleNamespace(
                    rerank=AsyncMock(
                        side_effect=RuntimeError("unavailable") if mode == "degraded" else
                        lambda query, docs: [scores[doc] for doc in docs]
                    )
                )
                with (
                    patch("app.retrieval.pipeline.get_embedder", return_value=embedder),
                    patch(
                        "app.retrieval.pipeline.vector_search",
                        new=AsyncMock(side_effect=[[shared, first_only], [shared, second_only]]),
                    ),
                    patch("app.retrieval.pipeline.keyword_search", new=AsyncMock(return_value=[])),
                    patch("app.retrieval.rerank.get_reranker", return_value=reranker),
                ):
                    result = await retrieve_many(
                        SimpleNamespace(), ["first facet", "second facet"], [uuid.uuid4()],
                        runtime_settings=runtime,
                    )

                self.assertEqual(
                    [shared.chunk_id, second_only.chunk_id], [row.chunk_id for row in result]
                )
                self.assertEqual({"first facet": 1, "second facet": 1}, result[0].query_ranks)
                self.assertEqual({"second facet": 2}, result[1].query_ranks)
                self.assertEqual([["first facet", "second facet"]], embedder.calls)
                if reranker is not None:
                    reranker.rerank.assert_awaited_once()

    async def test_return_pool_keeps_reranked_alternatives_without_more_provider_calls(self) -> None:
        first, alternate, second = (
            _candidate("first evidence"),
            _candidate("first alternate"),
            _candidate("second evidence"),
        )
        embedder = _Embedder()
        scores = {first.content: 3.0, alternate.content: 2.0, second.content: 1.0}
        reranker = SimpleNamespace(
            rerank=AsyncMock(side_effect=lambda query, docs: [scores[doc] for doc in docs])
        )
        runtime = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60, "rerank_top_k": 2}
        vector = AsyncMock(side_effect=[[first, alternate], [second]])
        keyword = AsyncMock(return_value=[])
        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=embedder),
            patch("app.retrieval.pipeline.vector_search", new=vector),
            patch("app.retrieval.pipeline.keyword_search", new=keyword),
            patch("app.retrieval.rerank.get_reranker", return_value=reranker),
        ):
            result = await retrieve_many(
                SimpleNamespace(), ["first facet", "second facet"], [uuid.uuid4()],
                runtime_settings=runtime, return_pool=True,
            )

        self.assertEqual(
            [first.chunk_id, alternate.chunk_id, second.chunk_id],
            [row.chunk_id for row in result],
        )
        self.assertEqual({"first facet": 2}, result[1].query_ranks)
        self.assertEqual([["first facet", "second facet"]], embedder.calls)
        reranker.rerank.assert_awaited_once()
        self.assertEqual(2, vector.await_count)
        self.assertEqual(2, keyword.await_count)

    async def test_extra_candidates_only_receive_current_retrieval_provenance(self) -> None:
        previous, shared, current = (
            _candidate("previous only"), _candidate("shared"), _candidate("current only")
        )
        previous.query_ranks = {"old question": 1, "new question": 2}
        shared.query_ranks = {"old question": 2}
        runtime = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60, "rerank_top_k": 3}
        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=_Embedder()),
            patch(
                "app.retrieval.pipeline.vector_search",
                new=AsyncMock(return_value=[shared, current]),
            ),
            patch("app.retrieval.pipeline.keyword_search", new=AsyncMock(return_value=[])),
            patch("app.retrieval.rerank.get_reranker", return_value=None),
        ):
            result = await retrieve_many(
                SimpleNamespace(), ["new question"], [uuid.uuid4()],
                runtime_settings=runtime, extra_candidates=[previous, shared], return_pool=True,
            )

        ranks = {row.chunk_id: row.query_ranks for row in result}
        self.assertEqual({}, ranks[previous.chunk_id])
        self.assertEqual({"new question": 1}, ranks[shared.chunk_id])
        self.assertEqual({"new question": 2}, ranks[current.chunk_id])
        self.assertEqual({"old question": 1, "new question": 2}, previous.query_ranks)
        self.assertEqual({"old question": 2}, shared.query_ranks)

    async def test_single_query_keeps_remote_rerank_order(self) -> None:
        first, second = _candidate("first"), _candidate("second")
        reranker = SimpleNamespace(rerank=AsyncMock(return_value=[1.0, 2.0]))
        runtime = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60, "rerank_top_k": 2}
        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=_Embedder()),
            patch("app.retrieval.pipeline.vector_search", new=AsyncMock(return_value=[first, second])),
            patch("app.retrieval.pipeline.keyword_search", new=AsyncMock(return_value=[])),
            patch("app.retrieval.rerank.get_reranker", return_value=reranker),
        ):
            result = await retrieve_many(
                SimpleNamespace(), ["query", " query "], [uuid.uuid4()],
                runtime_settings=runtime, top_k=1,
            )

        self.assertEqual([second.chunk_id], [row.chunk_id for row in result])
        self.assertEqual({"query": 2}, result[0].query_ranks)
        reranker.rerank.assert_awaited_once()


class QueryCoverageTest(unittest.TestCase):
    def test_ranked_for_query_uses_current_order_for_ties_and_omits_unmatched(self) -> None:
        first, tied, worse, unmatched = (
            _candidate("first"), _candidate("tied"), _candidate("worse"), _candidate("unmatched")
        )
        first.query_ranks = {"facet": 1}
        tied.query_ranks = {"facet": 1}
        worse.query_ranks = {"facet": 2}

        result = ranked_for_query([worse, tied, unmatched, first], "facet")

        self.assertEqual([tied, first, worse], result)
        self.assertEqual([], ranked_for_query([first], "missing facet"))

    def test_unrepresented_query_does_not_claim_an_unmatched_candidate(self) -> None:
        unmatched, first, second = _candidate("unmatched"), _candidate("first"), _candidate("second")
        first.query_ranks = {"first facet": 1}
        second.query_ranks = {"second facet": 1}

        result = prioritize_query_coverage(
            [unmatched, second, first], ["first facet", "missing facet", "second facet"]
        )

        self.assertEqual([first, second, unmatched], result)


class RetrievalModeTest(unittest.IsolatedAsyncioTestCase):
    async def test_vector_ablation_never_queries_keyword_index(self) -> None:
        candidate = _candidate("vector evidence")
        embedder = _Embedder()
        keyword = AsyncMock()
        runtime = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60, "rerank_top_k": 8}
        kb_id = uuid.uuid4()
        vector = AsyncMock(return_value=[candidate])
        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=embedder),
            patch("app.retrieval.pipeline.vector_search", new=vector),
            patch("app.retrieval.pipeline.keyword_search", new=keyword),
            patch("app.retrieval.rerank.get_reranker", return_value=None),
        ):
            result = await retrieve_many(
                SimpleNamespace(), ["query"], [kb_id],
                runtime_settings=runtime, retrieval_mode="vector",
            )
        self.assertEqual([candidate.chunk_id], [row.chunk_id for row in result])
        self.assertEqual([["query"]], embedder.calls)
        self.assertEqual([kb_id], vector.await_args.args[2])
        keyword.assert_not_awaited()

    async def test_keyword_ablation_never_calls_embedding_or_vector_provider(self) -> None:
        candidate = _candidate("keyword evidence")
        runtime = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60, "rerank_top_k": 8}
        kb_id = uuid.uuid4()
        keyword = AsyncMock(return_value=[candidate])
        vector = AsyncMock()
        with (
            patch("app.retrieval.pipeline.get_embedder") as get_embedder,
            patch("app.retrieval.pipeline.vector_search", new=vector),
            patch("app.retrieval.pipeline.keyword_search", new=keyword),
            patch("app.retrieval.rerank.get_reranker", return_value=None),
        ):
            result = await retrieve_many(
                SimpleNamespace(), ["query"], [kb_id],
                runtime_settings=runtime, retrieval_mode="keyword",
            )
        self.assertEqual([candidate.chunk_id], [row.chunk_id for row in result])
        self.assertEqual([kb_id], keyword.await_args.args[2])
        get_embedder.assert_not_called()
        vector.assert_not_awaited()

    async def test_unknown_mode_is_rejected_before_model_work(self) -> None:
        with patch("app.retrieval.pipeline.get_embedder") as get_embedder:
            with self.assertRaisesRegex(ValueError, "unsupported retrieval mode"):
                await retrieve_many(
                    SimpleNamespace(), ["query"], [],
                    runtime_settings={}, retrieval_mode="unsupported",
                )
        get_embedder.assert_not_called()



class RerankPoolTest(unittest.IsolatedAsyncioTestCase):
    """Batch 4 E4: the reranker sees ``rerank_pool_size`` candidates."""

    async def _rerank_inputs(self, runtime: dict, *, candidate_count: int = 30) -> list[str]:
        candidates = [_candidate(f"evidence {index}") for index in range(candidate_count)]
        for index, candidate in enumerate(candidates):
            candidates[index] = Candidate(**{**candidate.__dict__, "heading_path": f"Doc > S{index}",
                                             "vector_score": 1 - index / 100})
        reranker = _Reranker()
        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=_Embedder()),
            patch("app.retrieval.pipeline.vector_search", new=AsyncMock(return_value=candidates)),
            patch("app.retrieval.pipeline.keyword_search", new=AsyncMock(return_value=[])),
            patch("app.retrieval.rerank.get_reranker", return_value=reranker),
        ):
            result = await retrieve_many(
                SimpleNamespace(), ["question"], [uuid.uuid4()],
                runtime_settings={"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60,
                                  "rerank_top_k": 2, **runtime},
            )
        self.assertEqual(2, len(result))
        return reranker.calls[0][1]

    async def test_default_pool_widens_to_configured_default(self) -> None:
        self.assertEqual(24, len(await self._rerank_inputs({"rerank_provider": "api"})))

    async def test_explicit_zero_pool_falls_back_to_rerank_top_k(self) -> None:
        self.assertEqual(
            2,
            len(await self._rerank_inputs({"rerank_provider": "api", "rerank_pool_size": 0})),
        )

    async def test_pool_size_widens_the_reranked_pool(self) -> None:
        docs = await self._rerank_inputs({"rerank_provider": "api", "rerank_pool_size": 10})
        self.assertEqual(10, len(docs))
        self.assertEqual("Doc > S0\nevidence 0", docs[0])

    async def test_pool_size_needs_a_reranker(self) -> None:
        self.assertEqual(2, len(await self._rerank_inputs({"rerank_provider": "none", "rerank_pool_size": 10})))

    async def test_content_mode_omits_the_heading_path(self) -> None:
        docs = await self._rerank_inputs({"rerank_provider": "api", "rerank_input": "content"})
        self.assertEqual("evidence 0", docs[0])

    async def test_heading_content_prefixes_the_heading_path(self) -> None:
        docs = await self._rerank_inputs({"rerank_provider": "api", "rerank_input": "heading_content"})
        self.assertEqual("Doc > S0\nevidence 0", docs[0])


if __name__ == "__main__":
    unittest.main()
