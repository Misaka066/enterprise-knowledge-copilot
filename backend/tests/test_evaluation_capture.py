"""评测捕录直接覆盖生产召回/RAG边界，所有模型与检索传输均为内存夹具。"""
import asyncio
import json
import uuid
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.evaluation.capture import (
    capture_replay_inputs, record_module_input, replay_capture_active, update_prepared_messages,
)
from app.observability.execution_meter import ExecutionMeter, InvocationRecord
from app.rag.execution import (
    RagCompleted, RagExecutionDependencies, RagExecutionEngine, RagExecutionRequest, _execution_payload,
)
from app.rag.verifier import VerificationResult
from app.retrieval import pipeline
from app.retrieval.snapshot_scope import use_snapshot_versions
from app.retrieval.vector_search import Candidate


def _candidate(index):
    return Candidate(chunk_id=uuid.UUID(int=index), document_id=uuid.UUID(int=index + 10),
                     document_version_id=uuid.UUID(int=index + 20), knowledge_base_id=uuid.UUID(int=100),
                     seq=index, content=f"组件{index}由外壳保护。", heading_path=f"标题{index}",
                     page_from=index, page_to=index, score=1.0)


def test_capture_is_opt_in_and_freezes_each_invocation():
    class CannotCopy:
        def __deepcopy__(self, memo):
            raise AssertionError("inactive capture copied input")

    record_module_input("generation", unused=CannotCopy())
    candidate = _candidate(1)
    with capture_replay_inputs() as capture:
        record_module_input("rerank", candidates=[candidate])
        candidate.content = "later mutation"
        record_module_input("rerank", candidates=[candidate])
    snapshot = capture.snapshot()
    assert snapshot["module_inputs"] == {}
    assert [row["candidates"][0]["content"] for row in snapshot["module_invocations"]["rerank"]] == [
        "组件1由外壳保护。", "later mutation",
    ]
    json.dumps(snapshot)
    snapshot["module_invocations"].clear()
    assert capture.snapshot()["module_invocations"]
    assert not replay_capture_active()


def test_prepared_messages_replace_only_last_captured_invocation():
    template = [{"role": "system", "content": "template"},
                {"role": "system", "content": "Memory policy"},
                {"role": "user", "content": "question"}]
    prepared = deepcopy(template)
    prepared[0]["content"] = "actual variant prompt"
    with capture_replay_inputs() as capture:
        update_prepared_messages("generation", prepared)
        assert capture.snapshot()["module_invocations"] == {}
        record_module_input("generation", messages=template, context="first")
        record_module_input("generation", messages=template, context="second")
        update_prepared_messages("generation", prepared)
        update_prepared_messages("verification", prepared)
    rows = capture.snapshot()["module_invocations"]["generation"]
    assert len(rows) == 2 and rows[0]["messages"] == template
    assert rows[1]["messages"] == prepared and rows[1]["context"] == "second"
    prepared[1]["content"] = "later mutation"
    assert capture.snapshot()["module_invocations"]["generation"][1]["messages"][1]["content"] == "Memory policy"
    assert set(capture.snapshot()["module_invocations"]) == {"generation"}


@pytest.mark.asyncio
async def test_nested_capture_and_child_tasks_do_not_leak():
    async def child():
        record_module_input("generation", marker="inherited child must not write parent")
        update_prepared_messages("generation", [{"role": "system", "content": "child prompt"}])
        with capture_replay_inputs() as owned:
            record_module_input("generation", marker="child")
        return owned.snapshot()

    with capture_replay_inputs() as outer:
        record_module_input("generation", marker="outer")
        with capture_replay_inputs() as inner:
            record_module_input("generation", marker="inner")
        child_snapshot = await asyncio.create_task(child())
    assert outer.snapshot()["module_inputs"]["generation"] == {"marker": "outer"}
    assert inner.snapshot()["module_inputs"]["generation"] == {"marker": "inner"}
    assert child_snapshot["module_inputs"]["generation"] == {"marker": "child"}


@pytest.mark.asyncio
async def test_actual_rag_stream_captures_pre_rerank_and_pre_normalized_verification(monkeypatch):
    candidates = [_candidate(1), _candidate(2)]
    monkeypatch.setattr(pipeline, "get_embedder", lambda runtime: SimpleNamespace(embed=AsyncMock(return_value=[[.1]])))
    monkeypatch.setattr(pipeline, "vector_search", AsyncMock(return_value=candidates))
    monkeypatch.setattr(pipeline, "keyword_search", AsyncMock(return_value=[]))
    monkeypatch.setattr("app.retrieval.rerank.get_reranker", lambda runtime: None)
    seen = []

    class LLM:
        async def stream(self, messages, **kwargs):
            seen.append(deepcopy(messages))
            yield "组件2由外壳保护。[2]"

    async def verify(answer, pool, **kwargs):
        return VerificationResult(answer=answer, supported=True, status="supported", confidence=1,
                                  citations=[pool[1]], reason="verified", coverage="complete",
                                  verification_mode="llm_batch", claims_total=1, claims_supported=1)

    engine = RagExecutionEngine(dependencies=RagExecutionDependencies(
        retrieve_many=pipeline.retrieve_many, llm_factory=lambda *a, **kw: LLM(), verify_with_llm=verify,
    ))
    runtime = {"vector_top_k": 5, "keyword_top_k": 5, "rrf_k": 60, "rerank_top_k": 2,
               "enable_query_rewrite": False, "enable_verifier": True, "enable_regenerate": False}
    request = RagExecutionRequest(db=SimpleNamespace(), question="组件2如何保护？",
                                  kb_ids=[uuid.UUID(int=100)], history=[], memories=[], runtime_settings=runtime)
    with use_snapshot_versions([c.document_version_id for c in candidates]), capture_replay_inputs() as capture:
        events = [event async for event in engine.stream(request)]
    completed = next(event for event in events if isinstance(event, RagCompleted))
    modules = capture.snapshot()["module_inputs"]
    assert set(modules) == {"retrieval", "rerank", "generation", "verification", "memory"}
    assert modules["generation"]["messages"] == seen[0]
    assert modules["generation"]["purpose"] == "chat"
    assert "[2]" in modules["verification"]["answer"]
    assert "[1]" in completed.answer and "[2]" not in completed.answer
    assert [row["chunk_id"] for row in modules["rerank"]["candidates"]] == [str(c.chunk_id) for c in candidates]
    assert modules["verification"]["candidates"][1]["heading_path"] == "标题2"
    assert modules["retrieval"]["snapshot_version_ids"] == [str(c.document_version_id) for c in candidates]
    assert modules["memory"]["consumer"] == "rag"
    json.dumps(capture.snapshot())


def test_execution_payload_preserves_per_purpose_performance_and_invocations():
    records = [InvocationRecord(
        purpose="chat", latency_ms=1000, capability="llm", model="fixture",
        provider_ttft_ms=250, provider_tpot_ms=62.5, provider_output_span_ms=500, provider_token_out=9,
        provider_ttft_reason="measured", provider_tpot_reason="measured", usage_source="provider_reported",
    ), InvocationRecord(
        purpose="verifier", latency_ms=200, capability="llm", model="fixture",
        provider_ttft_reason="non_streaming", provider_tpot_reason="non_streaming",
    )]
    verification = VerificationResult(answer="ok", supported=True, status="supported",
                                      confidence=1, citations=[], reason="fixture")
    result = _execution_payload(ExecutionMeter(records=records), path="direct", corrections=0,
                                verification=verification)
    assert result["provider_ttft_ms"] is None
    assert result["provider_performance_by_purpose"]["chat"]["provider_ttft_ms"] == 250
    assert result["provider_performance_by_purpose"]["chat"]["provider_tpot_ms"] == 62.5
    assert result["provider_performance_by_purpose"]["verifier"]["provider_tpot_reason"] == "non_streaming"
    assert len(result["invocations"]) == 2
    assert all(not {"payload", "messages", "prompt"} & row.keys() for row in result["invocations"])
