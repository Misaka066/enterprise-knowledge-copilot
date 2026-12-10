"""G-11: the per-answer structured trace and its storage."""

import json
import unittest
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from app.models.conversation import MessageTrace
from app.providers.base import LLMResult
from app.rag.execution import (
    RagCompleted,
    RagExecutionDependencies,
    RagExecutionEngine,
    RagExecutionRequest,
)
from app.rag.generator import FALLBACK_NO_CONTEXT
from app.rag.prompt import build_chat_messages_with_budget
from app.rag.turn_trace import _digest
from app.rag.verifier import VerificationResult
from app.retrieval.vector_search import Candidate
from app.services.chat_service import _store_turn_trace

QUESTION = "联系 zhang.san@corp.example 后，Incident Commander 与 Scribe 如何分工？"


def candidate(content: str, **fields) -> Candidate:
    return Candidate(
        chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(), seq=0, content=content, heading_path="Roles",
        page_from=1, page_to=1, score=0.9, **fields,
    )


class _LLM:
    def __init__(self, content: str) -> None:
        self.content = content

    async def generate(self, messages, **kwargs):
        return LLMResult(content=self.content, token_in=10, token_out=5, cost=0.01)


async def _no_graph(*args, **kwargs):
    return []


def _engine(pool, draft, verification):
    async def retrieve_many(db, queries, kb_ids, **kwargs):
        return pool

    async def verify(answer, candidates, **kwargs):
        return verification

    return RagExecutionEngine(dependencies=RagExecutionDependencies(
        retrieve_many=retrieve_many, graph_search=_no_graph,
        llm_factory=lambda runtime, **kwargs: _LLM(draft), verify_with_llm=verify,
    ))


def _request(**settings):
    return RagExecutionRequest(
        db=SimpleNamespace(), question=QUESTION, kb_ids=[uuid.uuid4()], history=[], memories=[],
        runtime_settings={
            "enable_graphrag": False, "enable_verifier": True, "enable_regenerate": False,
            "max_generation_context_chunks": 2, "max_prompt_tokens": 6000, **settings,
        },
    )


class EngineTraceTest(unittest.IsolatedAsyncioTestCase):
    async def _completed(self, engine, request) -> RagCompleted:
        events = [event async for event in engine.stream(request)]
        return next(event for event in events if isinstance(event, RagCompleted))

    async def test_trace_records_ranks_context_and_claims_without_text(self) -> None:
        scribe = candidate("Scribe 持续记录事故时间线。", query_ranks={QUESTION: 1},
                           vector_score=0.8, keyword_score=0.4, fusion_score=0.03)
        commander = candidate("Incident Commander 统筹事故响应。", query_ranks={QUESTION: 2})
        spare = candidate("postmortem owner 由 IC 指定。", query_ranks={QUESTION: 3})
        draft = "Incident Commander 负责批准所有变更 [2]。Scribe 负责持续记录事故时间线 [1]。"
        verification = VerificationResult(
            answer=FALLBACK_NO_CONTEXT, supported=False, status="partial", confidence=0.35,
            citations=[], reason="llm_claims_partial:1/2", claims_total=2, claims_supported=1,
            coverage="complete", verification_mode="llm_batch",
            unsupported_claims=["Incident Commander 负责批准所有变更"],
        )
        completed = await self._completed(
            _engine([scribe, commander, spare], draft, verification), _request()
        )
        trace = completed.turn_trace

        self.assertEqual(1, trace["trace_version"])
        self.assertEqual("partial", trace["path"])
        self.assertIn("[EMAIL_1]", trace["question"]["planned"])
        [initial] = trace["retrieval"]
        self.assertEqual("initial", initial["round"])
        self.assertEqual([str(item.chunk_id) for item in (scribe, commander, spare)],
                         [row["chunk_id"] for row in initial["candidates"]])
        self.assertEqual({"0": 1}, initial["candidates"][0]["query_ranks"])
        self.assertEqual(0.8, initial["candidates"][0]["vector_score"])
        self.assertEqual(str(scribe.document_version_id), initial["candidates"][0]["version_id"])
        self.assertEqual([{"chunk_id": str(spare.chunk_id), "reason": "chunk_limit"}],
                         trace["context"]["dropped"])
        self.assertEqual([(1, str(scribe.chunk_id)), (2, str(commander.chunk_id))],
                         [(row["citation"], row["chunk_id"]) for row in trace["context"]["packed"]])
        self.assertEqual(
            [{"sha256": _digest("Scribe 负责持续记录事故时间线"), "citations": [1], "verdict": "supported"}],
            trace["verification"]["claims"][:1],
        )
        self.assertEqual([_digest("Incident Commander 负责批准所有变更")],
                         trace["verification"]["removed_claim_sha256"])
        self.assertEqual(completed.execution["calls_by_purpose"], trace["calls"]["by_purpose"])

        stored = json.dumps(trace, ensure_ascii=False)
        for text in ("zhang.san@corp.example", "持续记录事故时间线", "统筹事故响应", "批准所有变更"):
            self.assertNotIn(text, stored)

    async def test_a_failing_trace_never_affects_the_answer(self) -> None:
        scribe = candidate("Scribe 持续记录事故时间线。")
        verification = VerificationResult(
            answer="Scribe 持续记录事故时间线 [1]。", supported=True, status="supported",
            confidence=0.9, citations=[scribe], reason="supported", claims_total=1,
            claims_supported=1, coverage="complete", verification_mode="llm_batch",
        )
        with patch("app.rag.execution.build_turn_trace", side_effect=RuntimeError("boom")):
            completed = await self._completed(
                _engine([scribe], "Scribe 持续记录事故时间线 [1]。", verification), _request()
            )
        self.assertEqual({}, completed.turn_trace)
        self.assertEqual("Scribe 持续记录事故时间线 [1]。", completed.answer)


class PackerDropReasonTest(unittest.TestCase):
    def test_each_left_out_candidate_carries_its_reason(self) -> None:
        kept = candidate("A 组件由外壳保护。")
        oversized = candidate("过长的资料" * 3000)
        empty = candidate("   ")
        orphan = replace(candidate("邻接片段。"), neighbor_of=uuid.uuid4())
        _, trace = build_chat_messages_with_budget(
            "A 组件如何保护？", [kept, oversized, empty, orphan], max_prompt_tokens=1500,
        )
        self.assertEqual(
            {oversized.chunk_id: "prompt_budget", empty.chunk_id: "empty_content",
             orphan.chunk_id: "neighbor_seed_not_packed"},
            {item.chunk_id: reason for item, reason in trace["_dropped_candidates"]},
        )
        extra = candidate("B 组件有两个接口。")
        _, limited = build_chat_messages_with_budget(
            "A 组件如何保护？", [kept, extra], max_prompt_tokens=6000, max_context_chunks=1,
        )
        self.assertEqual([(extra, "chunk_limit")], limited["_dropped_candidates"])


class _NestedFails:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        raise RuntimeError("savepoint failed")


class _Nested:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class StoreTraceTest(unittest.IsolatedAsyncioTestCase):
    async def test_trace_expires_after_the_retention_period(self) -> None:
        added = []
        db = SimpleNamespace(begin_nested=_Nested, add=added.append)
        message_id = uuid.uuid4()
        before = datetime.now(timezone.utc)
        await _store_turn_trace(db, message_id, {"trace_version": 1, "route": "simple"})
        [row] = added
        self.assertIsInstance(row, MessageTrace)
        self.assertEqual(message_id, row.message_id)
        self.assertGreaterEqual(row.expires_at, before + timedelta(days=30))
        self.assertLess(row.expires_at, before + timedelta(days=30, minutes=1))

    async def test_a_failed_trace_insert_is_logged_not_raised(self) -> None:
        db = SimpleNamespace(begin_nested=_NestedFails, add=lambda row: None)
        with self.assertLogs("app.services.chat_service", level="WARNING") as logs:
            await _store_turn_trace(db, uuid.uuid4(), {"trace_version": 1})
        self.assertIn("message trace not stored", logs.output[0])


if __name__ == "__main__":
    unittest.main()
