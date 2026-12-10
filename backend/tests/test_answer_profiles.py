"""Behavior regressions for the bounded v3/v4 comparison."""

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
import uuid

import pytest

from app.evaluation.verifier_diagnostics import capture_verifier_diagnostics
from app.observability.context import bind_context, reset_context
from app.providers.base import LLMResult
from app.rag.execution import RagCompleted, RagExecutionDependencies, RagExecutionEngine, RagExecutionRequest
from app.rag.generator import FALLBACK_NOT_GROUNDED
from app.rag.prompt import (
    answer_prompt_manifest,
    build_chat_messages_with_budget,
    build_correction_messages_with_budget,
)
from app.rag.verifier import citation_issues, verify_answer_with_llm
from app.retrieval.vector_search import Candidate


def candidate():
    return Candidate(
        chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(), seq=1, content="只有管理员可以恢复设备访问，员工不得自行恢复。",
        heading_path="访问恢复", page_from=1, page_to=1, score=0.9,
    )


def supported_json():
    return json.dumps({"coverage": "complete", "missing_questions": [],
                       "claims": [{"index": 1, "status": "supported", "reason": "原文明确"}]})


def test_baseline_keeps_exact_frozen_prompt_and_correction_order():
    assert answer_prompt_manifest("baseline-v3")["canonical_sha256"] == (
        "9a940a2a0217a8739c65776d8847e305ef48b4af787bca87ed2fa8afc82b7d71"
    )
    history = [{"role": "user", "content": "谈的是恢复设备。"},
               {"role": "assistant", "content": "请继续提问。"}]
    messages, _ = build_chat_messages_with_budget("那我可以自行恢复吗？", [candidate()], history=history,
                                                 answer_profile="baseline-v3")
    corrected, _ = build_correction_messages_with_budget(
        messages, previous_answer="不能；管理员恢复 [1]。", reason="missing_or_invalid_citation",
        missing_questions=[], unsupported_claims=["不能"], answer_profile="baseline-v3",
    )
    assert corrected[:-2] + [corrected[-1]] == messages
    assert messages[1:3] == history
    assert corrected[-1]["content"].endswith("那我可以自行恢复吗？")
    assert json.loads(corrected[-2]["content"].split("\n", 1)[1])["previous_draft"].startswith("不能")


def test_candidate_feedback_is_last_and_budget_never_displaces_evidence():
    draft = "员工不能恢复；只有管理员可以恢复 [1]。越界事实 [9]。"
    issues = citation_issues(draft, 1)
    assert [(item["index"], item["failure"]) for item in issues] == [
        (1, "missing_citation"), (3, "citation_out_of_range")]
    messages, _ = build_chat_messages_with_budget("谁能恢复，员工可以吗？", [candidate()],
                                                 answer_profile="candidate-v4")
    before = deepcopy(messages)
    corrected, trace = build_correction_messages_with_budget(
        messages, previous_answer=draft * 2000, reason="missing_or_invalid_citation",
        missing_questions=["员工可以吗？"], unsupported_claims=["员工不能恢复", "越界事实"],
        citation_issues=issues, max_prompt_tokens=2400, answer_profile="candidate-v4",
    )
    assert messages == before
    assert corrected[:-1] == before
    assert trace["actual_prompt_tokens"] <= 2400
    assert trace["previous_draft_truncated"]
    payload = json.loads(corrected[-1]["content"].split("\n", 1)[1])
    assert json.loads(payload["citation_issues"]) == issues
    assert payload["missing_questions"] == "员工可以吗？"
    assert payload["previous_draft"] and (draft * 2000).startswith(payload["previous_draft"])


def truncating_verifier(requested, *, complete_at):
    """Verifier fake that cuts its JSON off below ``complete_at`` output tokens."""

    def factory(settings, *, purpose, max_output_tokens):
        assert purpose == "verifier"
        requested.append(max_output_tokens)

        async def generate(messages, **kwargs):
            cut = max_output_tokens < complete_at
            content = '{"coverage":"complete","claims":[' if cut else supported_json()
            return LLMResult(content=content, token_in=80, token_out=max_output_tokens if cut else 60,
                             raw={"id": "response-1", "choices": [{"finish_reason": "length" if cut else "stop",
                                  "message": {"reasoning_content": "NEVER_SAVE_REASONING"}}]})
        return SimpleNamespace(generate=generate)

    return factory


@pytest.mark.asyncio
async def test_truncated_verifier_retries_once_at_the_purpose_ceiling(monkeypatch):
    requested = []
    monkeypatch.setattr("app.rag.verifier.get_llm", truncating_verifier(requested, complete_at=2048))
    diagnostics = []
    token = bind_context(request_id="request-1", turn_id="turn-1")
    try:
        with capture_verifier_diagnostics(diagnostics):
            recovered = await verify_answer_with_llm("只有管理员可以恢复 [1]。", [candidate()],
                                                     question="谁能恢复？", answer_profile="baseline-v3")
    finally:
        reset_context(token)
    assert requested == [1024, 2048]
    assert recovered.supported
    attempts = diagnostics[0]["attempts"]
    assert [(item["cap"], item["truncated"]) for item in attempts] == [(1024, True), (2048, False)]
    assert attempts[0]["parse_failure"] and attempts[0]["finish_reason"] == "length"
    assert diagnostics[0]["parse_failure"] is None
    assert diagnostics[0]["identities"]["turn_id"] == "turn-1"
    assert "NEVER_SAVE_REASONING" not in json.dumps(diagnostics)


@pytest.mark.asyncio
async def test_still_truncated_verifier_stays_unavailable_with_truncation_reason(monkeypatch):
    requested = []
    monkeypatch.setattr("app.rag.verifier.get_llm", truncating_verifier(requested, complete_at=4096))
    result = await verify_answer_with_llm("只有管理员可以恢复 [1]。", [candidate()], question="谁能恢复？")
    assert requested == [1024, 2048]
    assert not result.supported and result.reason == "verifier_unavailable"
    assert result.degraded_reason == "verifier_output_truncated"


@pytest.mark.asyncio
async def test_truncation_retry_degrades_instead_of_aborting_at_the_call_limit(monkeypatch):
    from app.observability.execution_meter import ExecutionCallLimitError

    calls = []
    first = truncating_verifier(calls, complete_at=4096)

    def factory(settings, *, purpose, max_output_tokens):
        if calls:
            raise ExecutionCallLimitError("rag_call_limit_reached")
        return first(settings, purpose=purpose, max_output_tokens=max_output_tokens)

    monkeypatch.setattr("app.rag.verifier.get_llm", factory)
    diagnostics = []
    with capture_verifier_diagnostics(diagnostics):
        result = await verify_answer_with_llm("只有管理员可以恢复 [1]。", [candidate()], question="谁能恢复？")
    assert calls == [1024]
    assert result.reason == "verifier_unavailable" and result.degraded_reason == "verifier_output_truncated"
    assert diagnostics[0]["truncation_retry_skipped"] == "call_limit_reached"


@pytest.mark.asyncio
async def test_unparseable_complete_response_is_not_retried(monkeypatch):
    requested = []

    def factory(settings, *, purpose, max_output_tokens):
        requested.append(max_output_tokens)

        async def generate(messages, **kwargs):
            return LLMResult(content="无法判断", token_in=80, token_out=4,
                             raw={"choices": [{"finish_reason": "stop"}]})
        return SimpleNamespace(generate=generate)

    monkeypatch.setattr("app.rag.verifier.get_llm", factory)
    result = await verify_answer_with_llm("只有管理员可以恢复 [1]。", [candidate()], question="谁能恢复？")
    assert requested == [1024]
    assert result.reason == "verifier_unavailable" and result.degraded_reason == "verifier_unavailable"


@pytest.mark.asyncio
async def test_large_batch_starts_at_the_ceiling_and_is_not_retried(monkeypatch):
    requested = []
    monkeypatch.setattr("app.rag.verifier.get_llm", truncating_verifier(requested, complete_at=4096))
    answer = "\n".join(f"第 {index} 步：只有管理员可以恢复 [1]。" for index in range(1, 8))
    result = await verify_answer_with_llm(answer, [candidate()], question="怎么恢复？")
    assert requested == [2048]
    assert result.degraded_reason == "verifier_output_truncated"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,expected", [
    ({"coverage": "complete", "missing_questions": [], "claims": []}, "claim_count_mismatch"),
    ({"coverage": "complete", "missing_questions": [], "claims": [
        {"index": 1, "status": "supported", "reason": ""}]}, "missing_claim_reason"),
    ({"coverage": "complete", "missing_questions": [], "claims": [
        {"index": 2, "status": "supported", "reason": "text"}]}, "duplicate_or_out_of_range_claim_index"),
])
async def test_invalid_success_response_stays_unavailable_with_parse_diagnostic(monkeypatch, payload, expected):
    async def generate(*args, **kwargs):
        return LLMResult(content=json.dumps(payload))

    monkeypatch.setattr("app.rag.verifier.get_llm", lambda *args, **kwargs: SimpleNamespace(generate=generate))
    diagnostics = []
    with capture_verifier_diagnostics(diagnostics):
        result = await verify_answer_with_llm("管理员恢复 [1]。", [candidate()], answer_profile="candidate-v4")
    assert result.reason == "verifier_unavailable" and not result.supported
    assert diagnostics[0]["parse_failure"] == expected


@pytest.mark.asyncio
async def test_cancelled_diagnostics_are_isolated_and_secrets_are_redacted(monkeypatch):
    async def generate(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr("app.rag.verifier.get_llm", lambda *args, **kwargs: SimpleNamespace(generate=generate))
    diagnostics = []
    with capture_verifier_diagnostics(diagnostics, secrets=("private-value",)):
        with pytest.raises(asyncio.CancelledError):
            await verify_answer_with_llm("private-value 管理员恢复 [1]。", [candidate()])
    assert len(diagnostics) == 1 and diagnostics[0]["exception_type"] == "CancelledError"
    assert "private-value" not in json.dumps(diagnostics)
    await verify_answer_with_llm("无法基于知识库回答。", [candidate()])
    assert len(diagnostics) == 1


@pytest.mark.asyncio
async def test_candidate_corrects_once_then_refuses_without_guessing_citations():
    requests = []

    async def retrieve(*args, **kwargs):
        return [candidate()]

    async def stream(messages, **kwargs):
        requests.append(deepcopy(messages))
        yield "员工不能操作。只有管理员可以恢复 [1]。"

    engine = RagExecutionEngine(
        answer_profile="candidate-v4",
        dependencies=RagExecutionDependencies(retrieve_many=retrieve,
            llm_factory=lambda *args, **kwargs: SimpleNamespace(stream=stream)),
    )
    request = RagExecutionRequest(db=SimpleNamespace(), question="员工可以自行恢复吗？",
        kb_ids=[uuid.uuid4()], history=[], memories=[],
        runtime_settings={"enable_query_rewrite": False, "enable_verifier": True,
                          "enable_regenerate": True, "enable_agentic": False})
    events = [event async for event in engine.stream(request)]
    completed = next(event for event in events if isinstance(event, RagCompleted))
    assert len(requests) == 2
    assert completed.answer == FALLBACK_NOT_GROUNDED
    assert completed.verification.reason == "missing_or_invalid_citation"
    assert completed.execution["corrections"] == 1
    assert requests[1][:-1] == requests[0]
    assert "citation_issues" in requests[1][-1]["content"]
    assert engine.answer_prompt_manifest["semantic_version"] == "rag-answer-v4"


def test_unknown_internal_profile_is_rejected():
    with pytest.raises(ValueError, match="unknown_answer_profile"):
        RagExecutionEngine(answer_profile="unfrozen-profile")
