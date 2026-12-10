"""R-02 follow-up: same-section neighbour expansion of retrieved evidence.

Neighbours are structural additions, not retrieval hits: they are fetched under
the same knowledge-base and served-version constraints as retrieval, stop at a
section boundary, respect a small budget, sit right after their seed and are
marked so packing, tracing and the debug view can tell them apart.
"""
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.dialects import postgresql

from app.models.chunk import Chunk
from app.retrieval.neighbors import (
    NEIGHBOR_EXPANSION_MAX,
    attach_neighbors,
    expand_same_section_neighbors,
    neighbor_statement,
    plan_neighbor_keys,
)
from app.retrieval.pipeline import retrieve_many
from app.retrieval.vector_search import Candidate


def _candidate(seq: int, *, version_id=None, heading="报销 > 差旅", score=0.9, chunk_id=None) -> Candidate:
    return Candidate(
        chunk_id=chunk_id or uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=version_id or uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=seq,
        content=f"片段 {seq}",
        heading_path=heading,
        page_from=1,
        page_to=1,
        score=score,
        rerank_score=score,
    )


def _chunk(seed: Candidate, seq: int, *, heading=None, content=None, page=1) -> Chunk:
    return Chunk(
        id=uuid.uuid4(),
        document_id=seed.document_id,
        document_version_id=seed.document_version_id,
        knowledge_base_id=seed.knowledge_base_id,
        seq=seq,
        content=f"邻段 {seq}" if content is None else content,
        heading_path=seed.heading_path if heading is None else heading,
        page_from=page,
        page_to=page,
    )


class NeighborStatementTest(unittest.TestCase):
    def test_statement_restricts_kb_version_and_served_condition(self):
        version_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        sql = str(
            neighbor_statement([(version_id, 3), (version_id, 5)], [kb_id]).compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        self.assertIn("chunks.document_version_id = documents.current_version_id", sql)
        self.assertIn(f"chunks.knowledge_base_id IN ('{kb_id}')", sql)
        self.assertIn("chunks.seq = 3", sql)
        self.assertIn("chunks.seq = 5", sql)
        self.assertIn("JOIN documents ON documents.id = chunks.document_id", sql)

    def test_trial_preview_version_replaces_the_current_one_in_the_statement(self):
        version_id = uuid.uuid4()
        preview = uuid.uuid4()
        sql = str(
            neighbor_statement([(version_id, 1)], None, [preview]).compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        self.assertIn(f"chunks.document_version_id IN ('{preview}')", sql)
        self.assertIn("documents.id NOT IN (SELECT document_versions.document_id", sql)
        self.assertNotIn("knowledge_base_id IN", sql)


class NeighborPlanningTest(unittest.TestCase):
    def test_plans_both_sides_of_the_strongest_seeds_within_budget(self):
        version = uuid.uuid4()
        first, second, third = (
            _candidate(4, version_id=version),
            _candidate(9, version_id=version),
            _candidate(20, version_id=version),
        )

        keys = plan_neighbor_keys([first, second, third], budget=2)

        # Two seeds are enough to fill a budget of two; seq 0 lower bound and
        # already-present chunks are skipped.
        self.assertEqual([(version, 3), (version, 5), (version, 8), (version, 10)], keys)
        self.assertEqual([(version, 1)], plan_neighbor_keys([_candidate(0, version_id=version)], budget=2))
        neighbours_present = [_candidate(4, version_id=version), _candidate(5, version_id=version)]
        self.assertEqual([(version, 3), (version, 6)], plan_neighbor_keys(neighbours_present, budget=5))

    def test_attach_places_neighbours_after_their_seed_and_stops_at_sections(self):
        seed = _candidate(4, score=0.8)
        other = _candidate(7, score=0.5)
        before = _chunk(seed, 3)
        after = _chunk(seed, 5, heading="报销 > 住宿")
        rows = {(before.document_version_id, 3): before, (after.document_version_id, 5): after}

        result = attach_neighbors([seed, other], rows, budget=4)

        self.assertEqual([seed.chunk_id, before.id, other.chunk_id], [item.chunk_id for item in result])
        neighbour = result[1]
        self.assertEqual(seed.chunk_id, neighbour.neighbor_of)
        self.assertEqual(seed.score, neighbour.score)
        self.assertEqual(seed.rerank_score, neighbour.rerank_score)
        self.assertEqual("邻段 3", neighbour.content)
        self.assertIsNone(other.neighbor_of)

    def test_without_headings_the_expansion_stays_on_the_seed_page(self):
        # The fast PDF route keeps no heading path; the page is the only
        # structure left, so the previous page's tail is not a neighbour.
        seed = _candidate(4, heading="")
        seed.page_from = seed.page_to = 3
        previous_page = _chunk(seed, 3, heading="", page=2)
        same_page = _chunk(seed, 5, heading="", page=3)
        rows = {(seed.document_version_id, 3): previous_page, (seed.document_version_id, 5): same_page}

        result = attach_neighbors([seed], rows, budget=4)

        self.assertEqual([4, 5], [item.seq for item in result])
        # A chunk spanning onto the seed's page still counts as the same page.
        spanning = _chunk(seed, 3, heading="", page=2)
        spanning.page_to = 3
        rows[(seed.document_version_id, 3)] = spanning
        self.assertEqual([4, 3, 5], [item.seq for item in attach_neighbors([seed], rows, budget=4)])
        # Headings, when present, decide instead of pages.
        titled = _candidate(4, heading="报销 > 差旅")
        titled.page_from = titled.page_to = 3
        rows = {(titled.document_version_id, 3): _chunk(titled, 3, page=2)}
        self.assertEqual([4, 3], [item.seq for item in attach_neighbors([titled], rows, budget=4)])

    def test_budget_and_empty_neighbours(self):
        seeds = [_candidate(4, score=0.9), _candidate(14, score=0.7)]
        rows = {
            (seeds[0].document_version_id, 3): _chunk(seeds[0], 3),
            (seeds[0].document_version_id, 5): _chunk(seeds[0], 5),
            (seeds[1].document_version_id, 13): _chunk(seeds[1], 13, content="   "),
            (seeds[1].document_version_id, 15): _chunk(seeds[1], 15),
        }

        result = attach_neighbors(seeds, rows, budget=2)

        # The strongest seed spends the whole budget; the weaker one gets none.
        self.assertEqual([4, 3, 5, 14], [item.seq for item in result])
        widened = attach_neighbors(seeds, rows, budget=10)
        # Blank neighbours are never added.
        self.assertEqual([4, 3, 5, 14, 15], [item.seq for item in widened])
        self.assertEqual(seeds, attach_neighbors(seeds, rows, budget=0))


class NeighborExpansionTest(unittest.IsolatedAsyncioTestCase):
    async def test_expansion_fetches_once_and_clamps_the_budget(self):
        seed = _candidate(2)
        before = _chunk(seed, 1)
        db = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [before])))

        result = await expand_same_section_neighbors(db, [seed], [seed.knowledge_base_id], budget=NEIGHBOR_EXPANSION_MAX + 5)

        self.assertEqual([seed.chunk_id, before.id], [item.chunk_id for item in result])
        db.scalars.assert_awaited_once()
        self.assertEqual([seed], await expand_same_section_neighbors(db, [seed], [], budget=3))
        self.assertEqual([seed], await expand_same_section_neighbors(db, [seed], None, budget=0))

    async def test_retrieve_many_expands_after_rerank_only_when_enabled(self):
        seed = _candidate(2)
        before = _chunk(seed, 1)
        runtime = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60, "rerank_top_k": 8, "neighbor_expansion_chunks": 2}

        class Embedder:
            async def embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

        read_db = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [before])))

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def read_session(_db):
            yield read_db

        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=Embedder()),
            patch("app.retrieval.pipeline.isolated_read_session", new=read_session),
            patch("app.retrieval.pipeline.vector_search", new=AsyncMock(return_value=[seed])),
            patch("app.retrieval.pipeline.keyword_search", new=AsyncMock(return_value=[])),
            patch("app.retrieval.rerank.get_reranker", return_value=None),
        ):
            expanded = await retrieve_many(
                SimpleNamespace(), ["差旅报销"], [seed.knowledge_base_id], runtime_settings=runtime, return_pool=True
            )
            plain = await retrieve_many(
                SimpleNamespace(), ["差旅报销"], [seed.knowledge_base_id],
                runtime_settings={**runtime, "neighbor_expansion_chunks": 0}, return_pool=True,
            )

        self.assertEqual([seed.chunk_id, before.id], [item.chunk_id for item in expanded])
        self.assertEqual(seed.chunk_id, expanded[1].neighbor_of)
        self.assertEqual([seed.chunk_id], [item.chunk_id for item in plain])
        # The neighbour lookup ran exactly once, for the enabled call.
        self.assertEqual(1, read_db.scalars.await_count)

    async def test_top_k_bounds_hits_while_neighbours_ride_along(self) -> None:
        strong, weak = _candidate(2, score=0.9), _candidate(9, score=0.3)
        before = _chunk(strong, 1)
        runtime = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60, "rerank_top_k": 8, "neighbor_expansion_chunks": 2}

        class Embedder:
            async def embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

        read_db = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [before])))

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def read_session(_db):
            yield read_db

        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=Embedder()),
            patch("app.retrieval.pipeline.isolated_read_session", new=read_session),
            patch("app.retrieval.pipeline.vector_search", new=AsyncMock(return_value=[strong, weak])),
            patch("app.retrieval.pipeline.keyword_search", new=AsyncMock(return_value=[])),
            patch("app.retrieval.rerank.get_reranker", return_value=None),
        ):
            result = await retrieve_many(
                SimpleNamespace(), ["差旅报销"], [strong.knowledge_base_id], runtime_settings=runtime, top_k=1
            )

        # top_k=1 keeps only the strongest hit; its neighbour is still attached.
        self.assertEqual([strong.chunk_id, before.id], [item.chunk_id for item in result])
        self.assertEqual(strong.chunk_id, result[1].neighbor_of)

    async def test_engine_trace_counts_neighbour_chunks(self):
        from app.rag.execution import RagExecutionDependencies, RagExecutionEngine, RagExecutionRequest, RagPlanningState

        seed = _candidate(2)
        neighbour = Candidate(**{**seed.__dict__, "chunk_id": uuid.uuid4(), "seq": 1, "neighbor_of": seed.chunk_id})
        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(retrieve_many=AsyncMock(return_value=[seed, neighbour]))
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(), question="差旅报销", kb_ids=[seed.knowledge_base_id],
            history=[], memories=[], runtime_settings={"max_generation_context_chunks": 6},
        )
        planning = RagPlanningState(question="差旅报销", queries=["差旅报销"], route="rag", path="direct")

        retrieval = await engine._stage_retrieve(request, planning)

        self.assertEqual(2, retrieval.tool_call["result_count"])
        self.assertEqual(1, retrieval.tool_call["neighbor_chunks"])


class NeighborSerializationTest(unittest.IsolatedAsyncioTestCase):
    async def test_debug_response_marks_neighbours(self) -> None:
        from datetime import datetime, timezone

        from app.api.v1.retrieval_debug import retrieval_debug
        from app.deps import AuthContext
        from app.schemas.retrieval import RetrievalDebugRequest

        seed = _candidate(2)
        neighbour = Candidate(**{**seed.__dict__, "chunk_id": uuid.uuid4(), "seq": 3, "neighbor_of": seed.chunk_id})
        context = AuthContext(
            user=SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False),
            demo_session_id=None,
            expires_at=datetime.now(timezone.utc),
        )
        with (
            patch("app.api.v1.retrieval_debug.require_kb_ai_consume", new=AsyncMock()),
            patch("app.api.v1.retrieval_debug.preflight_user_budget", new=AsyncMock()),
            patch("app.api.v1.retrieval_debug.retrieve", new=AsyncMock(return_value=[seed, neighbour])),
        ):
            result = await retrieval_debug(
                seed.knowledge_base_id, RetrievalDebugRequest(query="差旅报销"), context=context, db=SimpleNamespace()
            )

        self.assertEqual([None, seed.chunk_id], [item.neighbor_of for item in result])


class NeighborSettingTest(unittest.TestCase):
    def test_setting_defaults_to_off_and_is_clamped(self):
        from app.services.settings_service import _normalize, default_settings

        self.assertEqual(0, default_settings()["neighbor_expansion_chunks"])
        self.assertEqual(NEIGHBOR_EXPANSION_MAX, _normalize({"neighbor_expansion_chunks": 99})["neighbor_expansion_chunks"])
        self.assertEqual(0, _normalize({"neighbor_expansion_chunks": -3})["neighbor_expansion_chunks"])
        self.assertEqual(3, _normalize({"neighbor_expansion_chunks": "3"})["neighbor_expansion_chunks"])


if __name__ == "__main__":
    unittest.main()
