from contextlib import asynccontextmanager
import unittest
import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from sqlalchemy.exc import OperationalError

from app.graph.builder import build_graph
from app.graph.extraction import (
    ExtractedEntity,
    ExtractedRelation,
    ExtractionResult,
    _parse_extraction,
    extract_from_chunk,
)
from app.graph.search import _nhop, _seed_entities, graph_search
from app.models.chunk import Chunk
from app.models.graph import Entity, EntityMention, Relation
from app.observability.budget import ModelBudgetExceededError
from app.providers.resilience import RetryPolicy, retry_read_async
from app.services.settings_service import default_settings, get_public_settings

DEV_RUNTIME = {"llm_provider": "dev", "llm_model": "dev-llm"}


def _entity(name: str, kb_id: uuid.UUID) -> Entity:
    return Entity(id=uuid.uuid4(), knowledge_base_id=kb_id, name=name, type="概念", description="")


def _chunk(kb_id: uuid.UUID, content: str) -> Chunk:
    return Chunk(
        id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=kb_id,
        seq=0,
        content=content,
        heading_path="",
        page_from=1,
        page_to=1,
        char_start=0,
        char_end=len(content),
        block_type="text",
        asset_id=None,
        parser_name="native",
        parse_confidence=1.0,
        bbox=None,
    )


class ExtractionParseTest(unittest.TestCase):
    def test_parses_entities_and_relations_dedupes_and_skips_self_loops(self) -> None:
        content = (
            '{"entities":[{"name":"差旅报销","type":"制度"},{"name":"差旅报销"},'
            '{"name":"提交时限","type":""}],'
            '"relations":[{"source":"差旅报销","target":"提交时限","type":"包含"},'
            '{"source":"X","target":"X"},{"source":"","target":"y"}]}'
        )
        result = _parse_extraction(content)
        self.assertEqual(["差旅报销", "提交时限"], [e.name for e in result.entities])
        self.assertEqual(1, len(result.relations))  # 自环与缺端点被丢弃
        self.assertEqual(("差旅报销", "提交时限", "包含"),
                         (result.relations[0].source, result.relations[0].target, result.relations[0].type))

    def test_unparseable_returns_empty(self) -> None:
        result = _parse_extraction("不是 JSON")
        self.assertEqual([], result.entities)
        self.assertEqual([], result.relations)


class DevExtractionTest(unittest.IsolatedAsyncioTestCase):
    async def test_dev_llm_extracts_deterministic_graph(self) -> None:
        result = await extract_from_chunk(
            "差旅报销制度规定报销周期为七个工作日。", runtime_settings=DEV_RUNTIME
        )
        self.assertTrue(result.entities)
        # 关系链长度 = 实体数 - 1。
        self.assertEqual(len(result.entities) - 1, len(result.relations))
        names = {e.name for e in result.entities}
        for rel in result.relations:
            self.assertIn(rel.source, names)
            self.assertIn(rel.target, names)

    async def test_graph_extraction_propagates_budget_exhaustion(self) -> None:
        budget_error = ModelBudgetExceededError(
            budget_date=date(2026, 7, 10),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.01"),
        )
        provider = type("Provider", (), {"generate": AsyncMock(side_effect=budget_error)})()
        with patch("app.graph.extraction.get_llm", return_value=provider):
            with self.assertRaises(ModelBudgetExceededError):
                await extract_from_chunk("差旅报销制度", runtime_settings={})


class SeedAndTraversalTest(unittest.TestCase):
    def test_seed_entities_match_by_name_overlap_and_substring(self) -> None:
        kb = uuid.uuid4()
        a = _entity("差旅报销", kb)
        b = _entity("提交时限", kb)
        c = _entity("食堂菜单", kb)
        seeds = _seed_entities("差旅报销的提交时限是多久", [a, b, c])
        seed_names = {e.name for e in seeds}
        self.assertIn("差旅报销", seed_names)
        self.assertIn("提交时限", seed_names)
        self.assertNotIn("食堂菜单", seed_names)

    def test_nhop_bounded_traversal(self) -> None:
        ids = [uuid.uuid4() for _ in range(4)]  # A-B-C-D 链
        rels = [
            Relation(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(),
                     source_entity_id=ids[0], target_entity_id=ids[1]),
            Relation(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(),
                     source_entity_id=ids[1], target_entity_id=ids[2]),
            Relation(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(),
                     source_entity_id=ids[2], target_entity_id=ids[3]),
        ]
        reach1 = _nhop({ids[0]}, rels, 1)
        self.assertEqual({ids[0], ids[1]}, reach1)
        reach2 = _nhop({ids[0]}, rels, 2)
        self.assertEqual({ids[0], ids[1], ids[2]}, reach2)


class FakeGraphSession:
    def __init__(self, *, entities=None, relations=None, mentions=None, chunks=None):
        self.entities = entities or []
        self.relations = relations or []
        self.mentions = mentions or []
        self.chunks = chunks or []

    async def scalars(self, statement):
        sql = str(statement).lower()
        if "entity_mentions" in sql:
            return list(self.mentions)
        if "entities" in sql:
            return list(self.entities)
        if "relations" in sql:
            return list(self.relations)
        if "chunks" in sql:
            return list(self.chunks)
        return []


class GraphSearchTest(unittest.IsolatedAsyncioTestCase):
    async def test_graph_search_retries_read_with_a_fresh_session(self) -> None:
        kb = uuid.uuid4()
        entity = _entity("差旅报销", kb)
        sessions = []

        @asynccontextmanager
        async def fresh_read_session(_db):
            session = object()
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

        load_entities = AsyncMock(
            side_effect=[
                OperationalError("SELECT", {}, RuntimeError("connection lost")),
                [entity],
            ]
        )
        with (
            patch("app.graph.search.isolated_read_session", new=fresh_read_session),
            patch("app.graph.search.retry_read_async", new=retry_without_delay),
            patch("app.graph.search._load_entities", new=load_entities),
            patch("app.graph.search._load_relations", new=AsyncMock(return_value=[])),
            patch("app.graph.search._load_mentions", new=AsyncMock(return_value=[])),
        ):
            candidates = await graph_search(object(), "差旅报销", [kb])

        self.assertEqual([], candidates)
        self.assertEqual(2, load_entities.await_count)
        self.assertEqual(2, len(sessions))

    async def test_graph_search_collects_neighborhood_evidence_chunks(self) -> None:
        kb = uuid.uuid4()
        a = _entity("差旅报销", kb)
        b = _entity("提交时限", kb)
        unrelated = _entity("食堂菜单", kb)
        chunk1 = _chunk(kb, "差旅报销需在行程结束后7天内提交。")
        chunk2 = _chunk(kb, "提交时限为7个工作日。")
        relation = Relation(
            id=uuid.uuid4(), knowledge_base_id=kb,
            source_entity_id=a.id, target_entity_id=b.id,
            relation_type="包含", evidence_chunk_id=chunk1.id,
        )
        mentions = [
            EntityMention(id=uuid.uuid4(), entity_id=a.id, chunk_id=chunk1.id),
            EntityMention(id=uuid.uuid4(), entity_id=b.id, chunk_id=chunk2.id),
        ]
        db = FakeGraphSession(
            entities=[a, b, unrelated], relations=[relation], mentions=mentions, chunks=[chunk1, chunk2]
        )

        candidates = await graph_search(db, "差旅报销的提交时限", [kb], max_chunks=6)

        ids = {c.chunk_id for c in candidates}
        self.assertEqual({chunk1.id, chunk2.id}, ids)
        self.assertTrue(all(c.source_ref == "graph" for c in candidates))
        # chunk1 提及种子实体 A,应排在最前(local 优先)。
        self.assertEqual(chunk1.id, candidates[0].chunk_id)

    async def test_graph_search_returns_empty_without_seed_match(self) -> None:
        kb = uuid.uuid4()
        db = FakeGraphSession(entities=[_entity("食堂菜单", kb)])
        candidates = await graph_search(db, "差旅报销时限", [kb])
        self.assertEqual([], candidates)

    async def test_graph_search_empty_kb_ids(self) -> None:
        self.assertEqual([], await graph_search(FakeGraphSession(), "q", []))


class FakeBuildSession:
    def __init__(self, chunks):
        self.chunks = chunks
        self.added = []

    async def execute(self, statement):
        return None

    async def scalars(self, statement):
        return list(self.chunks)

    async def flush(self):
        return None

    def add(self, item):
        self.added.append(item)


class BuildGraphTest(unittest.IsolatedAsyncioTestCase):
    async def test_identical_chunk_reuses_cached_graph_extraction(self) -> None:
        kb = uuid.uuid4()
        first_chunk = _chunk(kb, "Scribe 持续记录事故时间线。")
        first_chunk.block_metadata = {"_pipeline": {"signature": "same"}}
        extraction = ExtractionResult(
            entities=[ExtractedEntity(name="Scribe", type="角色")],
            relations=[
                ExtractedRelation(source="Scribe", target="事故时间线", type="记录")
            ],
        )
        first_db = FakeBuildSession([first_chunk])
        with patch(
            "app.graph.builder.extract_from_chunk",
            new=AsyncMock(return_value=extraction),
        ) as extractor:
            await build_graph(first_db, kb, runtime_settings={"llm_model": "dev-llm"})
        extractor.assert_awaited_once()

        second_chunk = _chunk(kb, first_chunk.content)
        second_chunk.block_metadata = first_chunk.block_metadata
        second_db = FakeBuildSession([second_chunk])
        with patch(
            "app.graph.builder.extract_from_chunk",
            new=AsyncMock(side_effect=AssertionError("must reuse extraction")),
        ) as extractor:
            stats = await build_graph(second_db, kb, runtime_settings={"llm_model": "dev-llm"})

        extractor.assert_not_awaited()
        self.assertEqual(1, stats["chunks"])
        self.assertTrue(any(isinstance(item, EntityMention) for item in second_db.added))

    async def test_build_graph_upserts_entities_relations_mentions(self) -> None:
        kb = uuid.uuid4()
        db = FakeBuildSession([_chunk(kb, "差旅报销制度规定报销周期为七个工作日。")])

        stats = await build_graph(db, kb, runtime_settings=DEV_RUNTIME)

        self.assertGreaterEqual(stats["entities"], 1)
        self.assertGreaterEqual(stats["relations"], 1)
        self.assertEqual(1, stats["chunks"])
        self.assertTrue(any(isinstance(item, Entity) for item in db.added))
        self.assertTrue(any(isinstance(item, EntityMention) for item in db.added))
        self.assertTrue(any(isinstance(item, Relation) for item in db.added))
        # 关系端点实体一定已建。
        entity_ids = {item.id for item in db.added if isinstance(item, Entity)}
        for relation in [item for item in db.added if isinstance(item, Relation)]:
            self.assertIn(relation.source_entity_id, entity_ids)
            self.assertIn(relation.target_entity_id, entity_ids)

    async def test_build_graph_runs_extractions_concurrently(self) -> None:
        # finding-03: many chunks should be extracted under a concurrency cap,
        # not strictly serially. We simulate a slow extract_from_chunk and
        # verify total elapsed time is much less than chunks * per_call.
        import asyncio
        import time

        kb = uuid.uuid4()
        chunks = [_chunk(kb, f"chunk content {i}") for i in range(8)]
        extraction = ExtractionResult(entities=[], relations=[])

        call_started: list[float] = []

        async def slow_extract(content: str, runtime_settings: dict) -> ExtractionResult:
            call_started.append(time.monotonic())
            await asyncio.sleep(0.05)
            return extraction

        db = FakeBuildSession(chunks)
        with patch(
            "app.graph.builder.extract_from_chunk",
            new=slow_extract,
        ):
            start = time.monotonic()
            await build_graph(db, kb, runtime_settings={})
            elapsed = time.monotonic() - start

        # Serial would take ~8 * 50ms = 400ms. Concurrency=8 allows all 8 to
        # run in ~50-100ms. Use a generous bound to avoid CI flake.
        self.assertLess(elapsed, 0.3, f"extraction appears serial: {elapsed:.3f}s")
        # All 8 calls started (i.e. they overlapped).
        self.assertEqual(8, len(call_started))
        # Max gap between first and last start should be small (concurrent).
        self.assertLess(max(call_started) - min(call_started), 0.2)

    async def test_build_graph_aggregates_extraction_failures(self) -> None:
        from app.graph.builder import GraphExtractionError

        kb = uuid.uuid4()
        chunks = [_chunk(kb, f"content {i}") for i in range(3)]

        async def failing_extract(content: str, runtime_settings: dict) -> ExtractionResult:
            raise RuntimeError("LLM exploded")

        db = FakeBuildSession(chunks)
        with patch(
            "app.graph.builder.extract_from_chunk",
            new=failing_extract,
        ):
            with self.assertRaises(GraphExtractionError) as caught:
                await build_graph(db, kb, runtime_settings={})

        self.assertIn("3/3", str(caught.exception))
        self.assertIn("RuntimeError", str(caught.exception))

    async def test_build_graph_aggregates_budget_exceeded_failures(self) -> None:
        # finding-03: the real extract_from_chunk swallows generic Exceptions
        # and returns an empty ExtractionResult. Only ModelBudgetExceededError
        # (and CancelledError) propagate to build_graph's failure aggregator.
        # This test uses the real exception type so the assertion reflects
        # production behaviour, not just the mocked RuntimeError above.
        from app.graph.builder import GraphExtractionError

        kb = uuid.uuid4()
        chunks = [_chunk(kb, f"content {i}") for i in range(2)]

        async def budget_exhausted_extract(
            content: str, runtime_settings: dict
        ) -> ExtractionResult:
            raise ModelBudgetExceededError(
                budget_date=date(2026, 8, 6),
                limit=Decimal("1.00"),
                spent=Decimal("1.00"),
                reserved=Decimal("0"),
                requested=Decimal("0.01"),
            )

        db = FakeBuildSession(chunks)
        with patch(
            "app.graph.builder.extract_from_chunk",
            new=budget_exhausted_extract,
        ):
            with self.assertRaises(GraphExtractionError) as caught:
                await build_graph(db, kb, runtime_settings={})

        self.assertIn("2/2", str(caught.exception))
        self.assertIn("ModelBudgetExceededError", str(caught.exception))

    async def test_build_graph_swallows_generic_extraction_errors(self) -> None:
        # finding-03: generic exceptions inside extract_from_chunk are caught
        # by that function itself and returned as empty ExtractionResult, so
        # build_graph completes successfully with zero entities/relations.
        kb = uuid.uuid4()
        chunks = [_chunk(kb, f"content {i}") for i in range(2)]

        async def swallowing_extract(
            content: str, runtime_settings: dict
        ) -> ExtractionResult:
            # Simulate the real extract_from_chunk's except-Exception branch.
            try:
                raise RuntimeError("transient LLM error")
            except Exception:
                return ExtractionResult()

        db = FakeBuildSession(chunks)
        with patch(
            "app.graph.builder.extract_from_chunk",
            new=swallowing_extract,
        ):
            stats = await build_graph(db, kb, runtime_settings={})

        self.assertEqual(2, stats["chunks"])
        self.assertEqual(0, stats["entities"])
        self.assertEqual(0, stats["relations"])


class GraphRagSettingsTest(unittest.IsolatedAsyncioTestCase):
    def test_default_settings_disable_graphrag(self) -> None:
        self.assertFalse(default_settings()["enable_graphrag"])

    async def test_public_settings_expose_graphrag_flag(self) -> None:
        class _NoRowSession:
            async def scalar(self, statement):
                return None

        public = await get_public_settings(_NoRowSession())
        self.assertIn("enable_graphrag", public)
        self.assertFalse(public["enable_graphrag"])


class ChatGraphAugmentationTest(unittest.IsolatedAsyncioTestCase):
    async def test_chat_merges_graph_candidates_when_graphrag_enabled(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from app.providers.base import LLMResult
        from app.rag.execution import (
            RagCompleted,
            RagExecutionDependencies,
            RagExecutionEngine,
            RagExecutionRequest,
        )
        from app.retrieval.vector_search import Candidate

        def _retrieval_candidate(content: str) -> Candidate:
            return Candidate(
                chunk_id=uuid.uuid4(),
                document_id=uuid.uuid4(),
                document_version_id=uuid.uuid4(),
                knowledge_base_id=uuid.uuid4(),
                seq=0,
                content=content,
                heading_path="制度",
                page_from=1,
                page_to=1,
                score=0.8,
            )

        kb_id = uuid.uuid4()
        vector_hit = _retrieval_candidate("向量召回片段。")
        graph_hit = _retrieval_candidate("图谱邻域片段。")
        runtime_settings = {
            "enable_agentic": False,
            "enable_graphrag": True,
            "enable_verifier": False,
            "max_generation_context_chunks": 6,
            "max_prompt_tokens": 6000,
            "rerank_provider": "none",
        }
        graph = AsyncMock(return_value=[graph_hit])
        observed_extra = []

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            observed_extra.extend(kwargs.get("extra_candidates") or [])
            return [vector_hit, *(kwargs.get("extra_candidates") or [])]

        class AnswerLLM:
            async def generate(self, messages, **kwargs):
                return LLMResult(content="向量和图谱证据均支持回答 [1] [2]。")

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=graph,
                llm_factory=lambda *args, **kwargs: AnswerLLM(),
            )
        )
        events = [
            event
            async for event in engine.stream(
                RagExecutionRequest(
                    db=SimpleNamespace(),
                    question="差旅报销时限",
                    kb_ids=[kb_id],
                    history=[],
                    memories=[],
                    runtime_settings=runtime_settings,
                )
            )
        ]
        completed = next(event for event in events if isinstance(event, RagCompleted))

        graph.assert_awaited_once()
        self.assertEqual([graph_hit.chunk_id], [item.chunk_id for item in observed_extra])
        self.assertEqual(
            {vector_hit.chunk_id, graph_hit.chunk_id},
            {item.chunk_id for item in completed.candidates},
        )


if __name__ == "__main__":
    unittest.main()
