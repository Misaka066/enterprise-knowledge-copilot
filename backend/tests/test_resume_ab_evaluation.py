"""Offline contracts for the frozen 64-trial replay controller. No paid calls."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import uuid

import pytest

from scripts import resume_ab_eval as ab


@pytest.mark.asyncio
async def test_explicit_same_model_judge_preserves_contract_with_ambient_connection(monkeypatch):
    from app.config import settings
    from app.observability import budget
    from app.services import settings_service
    runtime = {"llm_provider": "openai", "llm_model": "glm-candidate", "llm_base_url": "https://candidate.invalid/v1",
               "llm_api_key": "synthetic", "embedding_provider": "openai", "embedding_model": "embedding",
               "embedding_base_url": "https://embedding.invalid/v1", "enable_verifier": True,
               "enable_regenerate": True, "max_generation_context_chunks": 6}
    private = {"LLM_MODEL": "glm-candidate", "LLM_BASE_URL": runtime["llm_base_url"],
               "EMBEDDING_MODEL": "embedding", "EMBEDDING_BASE_URL": runtime["embedding_base_url"]}
    # Register restoration of the process-local settings the CLI already owns.
    for key in ("provider", "model", "base_url", "api_key", "input_cost_per_million", "output_cost_per_million"):
        monkeypatch.setattr(settings, "eval_judge_" + key, getattr(settings, "eval_judge_" + key))
    monkeypatch.setattr(settings, "eval_judge_connection_id", str(uuid.uuid4()))
    monkeypatch.setattr(settings_service, "get_effective_settings", AsyncMock(return_value=runtime))
    monkeypatch.setattr(budget, "resolve_runtime_pricing", lambda *args: {
        "billing_mode": "per_token", "input_price": Decimal("1"), "output_price": Decimal("1"),
        "request_price": Decimal("0"), "cost_basis": "fixture"})
    db = SimpleNamespace(rollback=AsyncMock())
    _, judge, _ = await ab.effective_runtime(db, private)
    assert judge["llm_model"] == runtime["llm_model"]
    assert judge["llm_base_url"] == runtime["llm_base_url"]
    assert settings.eval_judge_connection_id == ""
    db.rollback.assert_awaited_once()


@pytest.fixture
def evidence():
    case = {"case_id": "rag-dev-001", "question": "该如何处理？", "category": "fixture",
            "history": [{"role": "user", "content": "这是先前问题。"},
                        {"role": "assistant", "content": "这是原始会话答复。"}],
            "split": "dev", "expected_outcome": "answer", "expected_answer": "SECRET_GOLD_NOT_GENERATION",
            "evidence_anchors": [{"document_id": "doc", "quote": "证据一"}]}
    fixture = {"knowledge_base_id": str(uuid.UUID(int=300)),
               "documents": {"doc": {"document_id": str(uuid.UUID(int=100)),
                                      "version_id": str(uuid.UUID(int=200))}}, "chunks": []}
    texts = ["证据一要求提交工单。", *[f"其他证据 {index}。" for index in range(2, 7)]]
    candidates = []
    for index, text in enumerate(texts, 1):
        chunk_id = str(uuid.UUID(int=index))
        fixture["chunks"].append({"id": chunk_id, "document_id": "doc", "seq": index - 1, "content": text})
        candidates.append({"chunk_id": chunk_id, "content": text, "heading_path": "原文标题",
                           "page_from": 0, "page_to": 0})
    original_message = ab.rendered_user_message({"question": case["question"], "candidates": candidates})
    historical = {"case_id": case["case_id"], "group": "hybrid", "repeat": 1,
                  "retrieved_chunk_ids": [candidate["chunk_id"] for candidate in candidates],
                  "source_report": "output/resume-execution/optimization-v2/generation/example/report.json",
                  "generation_trace": {"drafts": ["OLD_BAD_DRAFT"], "messages": [
                      {"role": "system", "content": "OLD_SYSTEM_DO_NOT_COPY"}, *case["history"],
                      {"role": "user", "content": '修正反馈 {"previous_draft": "OLD_BAD_DRAFT"}'},
                      original_message]}}
    return case, historical, fixture


def snapshot_of(evidence):
    case, historical, fixture = evidence
    return ab.build_replay_snapshot(case, historical, fixture)


def inputs_for_store():
    return {"run_id": "offline-fixture", "matrix": ab.execution_matrix("offline-fixture"),
            "case_metadata": {case_id: {"expected_refusal": case_id in {
                f"rag-dev-{number:03d}" for number in ab.CASE_GROUPS["refusal"]}, "category": "fixture"}
                              for case_id in ab.CASE_IDS}}


def ledger(total="1.0", *, entries=10, outstanding="0", **extra):
    return {"database": ab.DATABASE, "actual_usd": total, "outstanding_usd": outstanding,
            "cumulative_usd": str(Decimal(total) + Decimal(outstanding)), "entry_count": entries,
            "guard_failures": [], "daily_ledger": [], **extra}


def complete_trial(store, trial, *, quality=False, failure=None):
    store.begin(trial, ledger())
    if failure:
        row = ab.failure_result(trial, failure)
    else:
        row = {**trial, "status": "failed" if quality else "completed", "execution_status": "completed",
               "quality_status": "failed" if quality else "scored", "failure_kind": "quality" if quality else None,
               "metrics": {key: None for key in ab.METRIC_KEYS}}
    store.complete(trial, row)
    settle_fake(store, trial)
    return row


def settle_fake(store, trial):
    ab.write_json(store.directory(trial) / "ledger.json", {
        **{key: trial[key] for key in ("run_id", "case_id", "profile", "repeat")},
        "manifest_sha256": store.manifest_sha256, "ledger_observed_total_usd": "1.0",
        "ledger_cost_delta_usd": "0", "ledger_entries": [], "ledger_after": ledger(),
    }, exclusive=True)


def test_import_and_matrix_never_load_settings_or_providers(tmp_path):
    code = f"""
import sys
sys.path.insert(0, {str(ab.BACKEND)!r})
from scripts import resume_ab_eval as ab
from app.providers.base import ProviderRequestNotSentError
assert len(ab.execution_matrix('offline')) == 64
error = ab.ProviderCostUncertaintyError('prior_possible_billable_attempt_shares_single_reservation')
assert isinstance(error, ProviderRequestNotSentError)
assert error.code == 'provider_attempt_cost_uncertain'
assert 'app.config' not in sys.modules
assert 'sqlalchemy' not in sys.modules
assert 'httpx' not in sys.modules
"""
    result = subprocess.run([sys.executable, "-I", "-c", code], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_fixed_matrix_and_counterbalanced_repeat():
    matrix = ab.execution_matrix("fixed")
    assert len(matrix) == len({ab.trial_key(row) for row in matrix}) == 64
    assert {row["case_id"] for row in matrix} == set(ab.CASE_IDS)
    assert [row["case_id"] for row in matrix[:8:2]] == list(ab.FIRST_CASES)
    assert [row["label"] for row in matrix[:32]] == ["A", "B"] * 16
    assert [row["label"] for row in matrix[32:]] == ["B", "A"] * 16
    assert [row["case_id"] for row in matrix[32::2]] == list(reversed([row["case_id"] for row in matrix[:32:2]]))
    assert [row["case_id"] for row in matrix[8:32:2]] == sorted(set(ab.CASE_IDS) - set(ab.FIRST_CASES))
    assert all(row["profile"] == ab.PROFILES[row["label"]] for row in matrix)
    assert {row["repeat"] for row in matrix[:32]} == {1}
    assert {row["repeat"] for row in matrix[32:]} == {2}


def test_replay_whitelists_original_evidence_and_history(evidence):
    case, historical, fixture = evidence
    snapshot = snapshot_of(evidence)
    serialized = json.dumps(snapshot["generation"], ensure_ascii=False)
    assert case["expected_answer"] not in serialized
    assert "OLD_BAD_DRAFT" not in serialized
    assert "OLD_SYSTEM_DO_NOT_COPY" not in serialized
    assert "expected_answer" not in serialized and "evidence_anchors" not in serialized
    assert snapshot["excluded_old_feedback_messages"] == 1
    assert snapshot["generation"]["history"] == case["history"]
    assert snapshot["generation"]["user_message"] == historical["generation_trace"]["messages"][-1]
    assert ab.rendered_user_message(snapshot["generation"]) == snapshot["generation"]["user_message"]
    assert snapshot["historical_retrieval_scores"] is None
    assert "synthetic_placeholder" in snapshot["internal_candidate_score_fields"]
    historical["generation_trace"]["messages"][-1]["content"] = "edited later"
    case["history"][0]["content"] = "edited later"
    fixture["chunks"][0]["content"] = "edited later"
    ab.verify_snapshot(snapshot)


@pytest.mark.parametrize("change", ["question", "history", "citation", "content", "duplicate", "feedback"])
def test_replay_rejects_mismatched_historical_evidence(evidence, change):
    case, historical, fixture = evidence
    if change == "question":
        case["question"] = "other question"
    elif change == "history":
        historical["generation_trace"]["messages"][1] = {"role": "user", "content": "other history"}
    elif change == "citation":
        historical["generation_trace"]["messages"][-1]["content"] = historical["generation_trace"]["messages"][-1]["content"].replace("[2]", "[7]")
    elif change == "content":
        fixture["chunks"][0]["content"] += "new content"
    elif change == "duplicate":
        historical["retrieved_chunk_ids"][1] = historical["retrieved_chunk_ids"][0]
    else:
        historical["generation_trace"]["messages"][-2]["content"] = "unrecognized extra instruction"
    with pytest.raises(ab.StudyError):
        ab.build_replay_snapshot(case, historical, fixture)


def test_snapshot_hash_and_generation_field_whitelist_prevent_gold_injection(evidence):
    snapshot = snapshot_of(evidence)
    snapshot["generation"]["expected_answer"] = "gold"
    snapshot["generation_sha256"] = ab.digest(snapshot["generation"])
    with pytest.raises(ab.StudyError, match="unapproved_fields"):
        ab.verify_snapshot(snapshot)
    snapshot = snapshot_of(evidence)
    snapshot["generation"]["candidates"][0]["content"] = "injected"
    with pytest.raises(ab.StudyError, match="snapshot_changed"):
        ab.verify_snapshot(snapshot)


@pytest.mark.asyncio
async def test_real_engine_replay_never_plans_or_retrieves_and_is_isolated(evidence):
    from app.rag.execution import RagCompleted, RagExecutionDependencies, RagExecutionRequest
    from app.rag.verifier import VerificationResult

    snapshot = snapshot_of(evidence)
    sent = []

    class Provider:
        async def stream(self, messages, **kwargs):
            sent.append(ab.clone(messages))
            yield "需要提交工单 [1]。"

    async def verify(answer, candidates, **kwargs):
        return VerificationResult(answer=answer, supported=True, status="supported", confidence=1.0,
                                  citations=[str(candidates[0].chunk_id)], reason="supported", coverage="complete")

    retrieve = AsyncMock(side_effect=AssertionError("live retrieval forbidden"))
    graph = AsyncMock(side_effect=AssertionError("live graph forbidden"))
    dependencies = RagExecutionDependencies(retrieve_many=retrieve, graph_search=graph,
                                           llm_factory=lambda *args, **kwargs: Provider(), verify_with_llm=verify)
    engines = [ab.make_replay_engine(snapshot, profile, dependencies=dependencies) for profile in ab.PROFILES.values()]
    snapshot["generation"]["history"][0]["content"] = "mutation must not leak"
    original = snapshot_of(evidence)
    for engine in engines:
        engine._plan = AsyncMock(side_effect=AssertionError("live planning forbidden"))
        request = RagExecutionRequest(db=object(), question=evidence[0]["question"], kb_ids=[],
                                      history=original["generation"]["history"], memories=[],
                                      runtime_settings={"max_prompt_tokens": 6000, "enable_query_rewrite": True,
                                                        "enable_verifier": True, "enable_regenerate": True})
        events = [event async for event in engine.stream(request)]
        assert isinstance(events[-1], RagCompleted)
        assert events[-1].route == ab.REPLAY_SCOPE
        assert events[-1].tool_calls[0]["tool"] == "replay_evidence"
        assert events[-1].messages[-1] == original["generation"]["user_message"]
        engine._plan.assert_not_awaited()
    retrieve.assert_not_awaited()
    graph.assert_not_awaited()
    assert sent[0][0] != sent[1][0]
    assert sent[0][1:] == sent[1][1:]
    assert ab.digest(sent[0][-1]) == original["original_user_message_sha256"]
    observed = ab.ProfileObservedEngine(engines[1], [])
    assert observed.answer_profile == "candidate-v4"
    assert observed.answer_prompt_manifest["semantic_version"] == "rag-answer-v4"


def test_replay_explicit_effective_budget_handles_missing_runtime_value(evidence):
    from app.rag.execution import RagExecutionRequest

    snapshot = snapshot_of(evidence)
    engine = ab.make_replay_engine(snapshot, "baseline-v3")
    request = RagExecutionRequest(db=object(), question=evidence[0]["question"], kb_ids=[],
                                 history=evidence[0]["history"], memories=[], runtime_settings={"max_prompt_tokens": None})
    planning = asyncio.run(engine._stage_plan(request))
    retrieval = asyncio.run(engine._stage_retrieve(request, planning))
    context = engine._stage_context(request, retrieval.candidates)
    assert context.messages[-1] == snapshot["generation"]["user_message"]


def test_budget_guard_rejects_unknown_unsettled_decreased_or_excess_cost():
    ab.ledger_guard(ledger(), known_floor=Decimal("0.9"), admission=Decimal("0.05"))
    failures = [ledger(database="production"), ledger(outstanding="0.1"), ledger(total="0.8"),
                ledger(total="20"), ledger(actual_usd=None), ledger(guard_failures=[{"code": "mismatch"}]),
                ledger(cumulative_usd="2")]
    for snapshot in failures:
        with pytest.raises(ab.StudyError):
            ab.ledger_guard(snapshot, known_floor=Decimal("0.9"))
    with pytest.raises(ab.StudyError, match="budget_exhausted"):
        ab.ledger_guard(ledger(total="19.99"), known_floor=Decimal("0.9"), admission=Decimal("0.05"))
    with pytest.raises(ab.StudyError, match="decreased"):
        ab.ledger_guard(ledger(entries=9), known_floor=Decimal("0.9"), previous=ledger(entries=10))


def test_budget_day_admission_keeps_whole_900_second_window():
    early = datetime(2026, 9, 9, 12, 0, tzinfo=timezone.utc)
    day, deadline = ab.budget_day_window(utc_now=early, clock=100)
    assert day == "2026-09-09" and deadline == 100 + 4 * 3600 - 5
    with pytest.raises(ab.StudyError, match="budget_day_window_too_short"):
        ab.budget_day_window(utc_now=datetime(2026, 9, 9, 15, 45, tzinfo=timezone.utc), clock=100)


@pytest.mark.parametrize("endpoint", ["http://example.test/v1", "https://user:password@example.test/v1",
                                      "https://example.test/v1?token=secret", "https://example.test/v1#fragment"])
def test_endpoint_identity_cannot_contain_secret_or_non_https_route(endpoint):
    with pytest.raises(ab.StudyError):
        ab.safe_endpoint(endpoint)


def test_returned_model_identifiers_are_explicit_and_preserved():
    for name in (*ab.HISTORICAL_RETURNED_MODELS, None):
        record = {"returned_model": name}
        ab.validate_returned_model(record)
        assert record["returned_model"] == name
    record = {"returned_model": "different-current-model"}
    with pytest.raises(ab.ProviderIdentityError):
        ab.validate_returned_model(record)
    assert record["identity_failure"] == ab.ProviderIdentityError.code


def test_lost_response_retry_is_not_covered_by_one_successful_ledger_entry():
    entries = [{"provider_call_id": "logical-call", "status": "settled", "actual_cost": "0.001",
                "reserved_cost": "0.05"}]
    first = {"ledger_provider_call_id": "logical-call", "http_status": None, "usage": None}
    retry = {"ledger_provider_call_id": "logical-call", "http_status": 200,
             "usage": {"prompt_tokens": 100, "completion_tokens": 10}}
    coverage = ab.http_cost_coverage([first, retry], entries)
    assert coverage["status"] == "uncertain" and coverage["covered_http_attempts"] == 0
    assert coverage["failures"][0]["code"] == "multiple_possible_billable_attempts_one_ledger_entry"
    with pytest.raises(ab.ProviderCostUncertaintyError) as error:
        ab.guard_retry_reservation([first], {"provider_call_id": "logical-call"})
    assert error.value.reason == "prior_possible_billable_attempt_shares_single_reservation"
    row = {"metrics": {"answer_correctness": 1.0}, "reason": "old_failure"}
    ab.apply_cost_uncertainty(row, error.value.reason)
    assert row["complete_cost_usd"] is None and row["ledger_cost_delta_usd"] is None
    assert row["failure_kind"] == "safety" and row["prior_result_reason"] == "old_failure"
    assert row["metrics"]["answer_correctness"] == 1.0


def test_explicit_429_rejection_and_full_failure_charge_are_separate():
    rejected = {"ledger_provider_call_id": "logical-call", "http_status": 429,
                "provider_error": {"code": "rate_limit_exceeded"}, "usage": None}
    success = {"ledger_provider_call_id": "logical-call", "http_status": 200,
               "usage": {"prompt_tokens": 100, "completion_tokens": 10}}
    entries = [{"provider_call_id": "logical-call", "status": "settled", "actual_cost": "0.001",
                "reserved_cost": "0.05"}]
    ab.guard_retry_reservation([rejected], {"provider_call_id": "logical-call"})
    coverage = ab.http_cost_coverage([rejected, success], entries)
    assert coverage["status"] == "complete" and coverage["explicit_429_rejections"] == 1
    unknown = {"ledger_provider_call_id": "logical-call", "http_status": None}
    assert ab.http_cost_coverage([unknown], entries)["status"] == "uncertain"
    entries[0].update(status="charged", actual_cost="0.05")
    assert ab.http_cost_coverage([unknown], entries)["status"] == "complete"
    assert not ab.explicit_unbilled_rejection({**rejected, "usage": {"completion_tokens": 1}})


@pytest.mark.asyncio
async def test_cost_uncertainty_is_sticky_before_another_model_dispatch():
    import httpx

    route = "https://example.test/v1/chat/completions"
    pacer = ab.make_identity_pacer({route: {"deepseek-v4-flash-0731"}})
    pacer.fatal_cost_error = "prior_possible_billable_attempt_shares_single_reservation"
    with pytest.raises(ab.ProviderCostUncertaintyError):
        await pacer.before_request(httpx.Request("POST", route, json={"model": "deepseek-v4-flash-0731"}))
    assert pacer.records == []


@pytest.mark.asyncio
async def test_verifier_swallowing_identity_error_cannot_start_judge_or_clear_fatal_state():
    import httpx

    route = "https://example.test/v1/chat/completions"
    pacer = ab.make_identity_pacer({route: {"deepseek-v4-flash-0731"}}, clock=lambda: 0,
                                   sleep=AsyncMock())
    request = httpx.Request("POST", route, json={"model": "deepseek-v4-flash-0731", "stream": False})
    await pacer.before_request(request)
    response = httpx.Response(200, request=request,
                              json={"model": "unknown-verifier-model", "choices": [{"message": {"content": "{}"}}]})
    # Simulate the verifier's existing graceful-degradation catch.
    try:
        await pacer.after_response(response)
    except Exception:
        pass
    assert pacer.fatal_identity_error == ab.ProviderIdentityError.code
    next_request = httpx.Request("POST", route, json={"model": "deepseek-v4-flash-0731", "stream": False})
    with pytest.raises(ab.ProviderIdentityError):
        await pacer.before_request(next_request)
    assert len(pacer.records) == 1
    degraded = {"status": "failed", "execution_status": "failed", "failure_kind": "infrastructure",
                "reason": "verifier_unavailable", "metrics": {"recall_at_k": 1.0}}
    ab.apply_identity_failure(degraded, pacer.records)
    assert degraded["failure_kind"] == "safety" and degraded["reason"] == ab.ProviderIdentityError.code
    assert degraded["prior_result_reason"] == "verifier_unavailable"
    assert degraded["metrics"]["recall_at_k"] == 1.0


@pytest.mark.asyncio
async def test_observed_engine_closes_before_fatal_verifier_guard_blocks_judge():
    from app.rag.execution import RagCompleted, RagExecutionRequest

    closed = []
    pacer = ab.make_identity_pacer({})
    pacer.fatal_identity_error = ab.ProviderIdentityError.code

    class Engine:
        async def stream(self, request):
            try:
                yield RagCompleted(answer="safe fallback", candidates=[], verification=object(),
                                   messages=[], trace_id="trace", route="retrieval_replay", tool_calls=[], execution={})
            finally:
                closed.append(True)

    observed = ab.ProfileObservedEngine(Engine(), [], pacer=pacer)
    judge = Mock()
    with pytest.raises(ab.ProviderIdentityError):
        async for _ in observed.stream(RagExecutionRequest(db=object(), question="fixture", kb_ids=[],
                                                          history=[], memories=[], runtime_settings={})):
            pass
        judge()
    assert closed == [True] and observed.completed is not None
    judge.assert_not_called()


def test_all_sixteen_historical_cases_match_production_packing_for_both_profiles():
    if not ab.DEFAULT_HISTORY.is_file() or not ab.DEFAULT_FIXTURE.is_file():
        pytest.skip("requires the immutable synthetic historical study artifacts")
    dataset = ab.load_resume_dataset()
    historical = ab.read_json(ab.DEFAULT_HISTORY)
    fixture = ab.read_json(ab.DEFAULT_FIXTURE)
    cases = {case["case_id"]: case for case in dataset.select("dev")}
    rows = {(row["case_id"], row["group"]): row for row in historical["results"]}
    checked = 0
    for case_id in ab.CASE_IDS:
        snapshot = ab.build_replay_snapshot(cases[case_id], rows[case_id, "hybrid"], fixture)
        for profile in ab.PROFILES.values():
            assert ab.assert_production_packing(snapshot, profile) == ab.digest(ab.base_messages(snapshot, profile))
            checked += 1
    assert checked == 32


def test_shared_lock_prevents_concurrent_paid_controllers(tmp_path):
    with ab.paid_study_lock(tmp_path / "shared.lock"):
        with pytest.raises(ab.StudyError, match="shared_lock"):
            with ab.paid_study_lock(tmp_path / "shared.lock"):
                pass


def test_started_attempt_survives_cancel_and_only_not_run_can_resume(tmp_path):
    inputs = inputs_for_store()
    first, second = inputs["matrix"][:2]
    original = ab.AttemptStore(tmp_path, inputs, "manifest")
    original.begin(first, ledger())
    restarted = ab.AttemptStore(tmp_path, inputs, "manifest")
    assert restarted.rows()[0]["status"] == "attempting"
    assert restarted.recover_abandoned() == 1
    assert restarted.recover_abandoned() == 0
    row = restarted.rows()[0]
    assert row["reason"] == "interrupted_previous_process"
    assert row["failure_kind"] == "cancelled" and row["execution_status"] == "failed"
    assert row["ledger_cost_delta_usd"] is None and all(value is None for value in row["metrics"].values())
    assert restarted.streak() == 1
    with pytest.raises(ab.StudyError, match="next_pending"):
        restarted.begin(first, ledger())
    with pytest.raises(ab.StudyError, match="not_reconciled"):
        restarted.begin(second, ledger())
    settle_fake(restarted, first)
    restarted.begin(second, ledger())
    assert sum(row["status"] != "not_run" for row in restarted.rows()) == 2


def test_failure_streak_persists_and_quality_failure_resets_it(tmp_path):
    inputs = inputs_for_store()
    store = ab.AttemptStore(tmp_path, inputs, "manifest")
    complete_trial(store, inputs["matrix"][0], failure="first_infrastructure_error")
    store = ab.AttemptStore(tmp_path, inputs, "manifest")
    assert store.streak() == 1
    complete_trial(store, inputs["matrix"][1], quality=True)
    assert store.streak() == 0
    for index in (2, 3, 4):
        complete_trial(store, inputs["matrix"][index], failure="scoring_timeout")
        store = ab.AttemptStore(tmp_path, inputs, "manifest")
    assert store.streak() == 3
    assert store.stop_reason() == "consecutive_execution_or_scoring_failure_limit"
    with pytest.raises(ab.StudyError, match="already_stopped"):
        store.begin(inputs["matrix"][5], ledger())
    report = store.save_report()
    assert report["first_execution_failure"]["reason"] == "first_infrastructure_error"
    assert len(report["results"]) == 64 and report["summary"]["not_run"] == 59
    assert report["summary"]["refusal"]["expected_planned"] == 16


def test_safety_failure_halts_without_waiting_for_three(tmp_path):
    inputs = inputs_for_store()
    store = ab.AttemptStore(tmp_path, inputs, "manifest")
    trial = inputs["matrix"][0]
    store.begin(trial, ledger())
    store.complete(trial, ab.failure_result(trial, "identity_changed", kind="safety"))
    settle_fake(store, trial)
    assert store.streak() == 1 and store.stop_reason() == "identity_changed"
    with pytest.raises(ab.StudyError, match="already_stopped"):
        store.begin(inputs["matrix"][1], ledger())


def test_first_eight_gate_ignores_quality_failures_but_checks_execution(tmp_path):
    inputs = inputs_for_store()
    accepted = ab.AttemptStore(tmp_path / "accepted", inputs, "manifest")
    rejected = ab.AttemptStore(tmp_path / "rejected", inputs, "manifest")
    for trial in inputs["matrix"][:8]:
        complete_trial(accepted, trial, quality=True)
        complete_trial(rejected, trial, failure="network_failed" if trial["ordinal"] == 1 else None)
    assert accepted.gate() == "passed" and accepted.streak() == 0
    assert rejected.gate() == "failed" and rejected.streak() == 0
    assert rejected.stop_reason() == "first_eight_infrastructure_gate_failed"
    with pytest.raises(ab.StudyError, match="already_stopped"):
        rejected.begin(inputs["matrix"][8], ledger())


def test_no_65th_trial_no_retry_and_results_are_immutable(tmp_path):
    inputs = inputs_for_store()
    store = ab.AttemptStore(tmp_path, inputs, "manifest")
    for trial in inputs["matrix"]:
        complete_trial(store, trial)
    assert store.gate() == "passed" and len(store.rows()) == 64
    assert all(row["status"] == "completed" for row in store.rows())
    with pytest.raises(ab.StudyError, match="limit_reached"):
        store.begin(inputs["matrix"][0], ledger())
    with pytest.raises(FileExistsError):
        store.complete(inputs["matrix"][0], store.rows()[0])
    report = store.save_report()
    assert report["summary"]["attempted"] == 64 and report["summary"]["not_run"] == 0


def test_identity_tampering_and_out_of_order_attempts_fail_closed(tmp_path):
    inputs = inputs_for_store()
    store = ab.AttemptStore(tmp_path, inputs, "manifest")
    with pytest.raises(ab.StudyError, match="next_pending"):
        store.begin(inputs["matrix"][1], ledger())
    store.begin(inputs["matrix"][0], ledger())
    start_path = store.directory(inputs["matrix"][0]) / "start.json"
    start = ab.read_json(start_path)
    start["manifest_sha256"] = "changed"
    ab.write_json(start_path, start)
    with pytest.raises(ab.StudyError, match="identity_changed"):
        store.rows()


@pytest.mark.asyncio
async def test_cancellation_keeps_partial_scoring_and_unknown_cost(evidence, monkeypatch):
    from app.evaluation.provider_pacing import EvaluationRequestPacer
    from app.services import eval_service

    case, _, fixture = evidence
    snapshot = snapshot_of(evidence)
    trial = ab.execution_matrix("cancel-fixture")[0]
    diagnostics = {"generated_answer": "部分评分保留 [1]。", "citation_accuracy": 0.5,
                   "metric_unscored_reasons": {"faithfulness": "cancelled"}}

    async def cancelled(*args, **kwargs):
        exc = asyncio.CancelledError()
        exc.eval_partial_details = [diagnostics]
        exc.eval_partial_metrics = {"recall_at_k": 1.0}
        raise exc

    monkeypatch.setattr(eval_service, "run_eval", cancelled)
    db = SimpleNamespace(scalar=AsyncMock(return_value=None), add=Mock(), commit=AsyncMock(), rollback=AsyncMock())
    dataset = SimpleNamespace(manifest={"dataset_version": "fixture", "dataset_sha256": "d" * 64})
    pacer = EvaluationRequestPacer({}, interval_seconds=15, cooldown_seconds=60)
    manifest = {"base_messages_sha256": {trial["case_id"]: {"A": ab.digest(ab.base_messages(snapshot, trial["profile"]))}}}
    with pytest.raises(ab.CaseInterrupted) as stopped:
        await ab.evaluate_trial(db, trial=trial, snapshot=snapshot, case=case, fixture=fixture, dataset=dataset,
                                runtime={}, pacer=pacer, budget_day_deadline=pacer.clock() + 1000,
                                secrets=(), manifest=manifest)
    row = stopped.value.result
    assert row["failure_kind"] == "cancelled" and row["execution_status"] == "failed"
    assert row["metrics"]["recall_at_k"] == 1.0 and row["metrics"]["citation_accuracy"] == 0.5
    assert row["metrics"]["faithfulness"] is None and row["generated_answer"] == diagnostics["generated_answer"]
    assert row["ledger_cost_delta_usd"] is None and row["provider_invoice_cost_usd"] is None
    assert row["errors"][0]["code"] == "CancelledError"


@pytest.mark.asyncio
async def test_ledger_reconciliation_persists_unknown_cost_on_mismatch(tmp_path, monkeypatch):
    inputs = inputs_for_store()
    store = ab.AttemptStore(tmp_path, inputs, "manifest")
    trial = inputs["matrix"][0]
    store.begin(trial, ledger())
    store.complete(trial, ab.failure_result(trial, "transport_unknown"))
    monkeypatch.setattr(ab, "trial_ledger_entries", AsyncMock(return_value=[]))
    with pytest.raises(ab.StudyError, match="not_fully_attributed"):
        await ab.reconcile_trial_ledger(object(), store, trial, ledger(total="1.1", entries=11), Decimal("1"))
    row = store.rows()[0]
    assert row["ledger_cost_delta_usd"] is None
    assert not (store.directory(trial) / "ledger.json").exists()
    assert (store.directory(trial) / "ledger-error.json").is_file()
    assert store.stop_reason() == "ledger_anomaly_requires_review"


@pytest.mark.asyncio
async def test_uncovered_retry_keeps_ledger_known_and_complete_cost_null(tmp_path, monkeypatch):
    inputs = inputs_for_store()
    store = ab.AttemptStore(tmp_path, inputs, "manifest")
    trial = inputs["matrix"][0]
    store.begin(trial, ledger())
    result = {**trial, "status": "completed", "execution_status": "completed", "quality_status": "scored",
              "metrics": {"answer_correctness": 1.0}, "llm_http_attempts": [
                  {"ledger_provider_call_id": "logical-call", "http_status": None},
                  {"ledger_provider_call_id": "logical-call", "http_status": 200}]}
    store.complete(trial, result)
    entries = [{"provider_call_id": "logical-call", "provider": "openai", "model": "deepseek-v4-flash-0731",
                "currency": "USD", "status": "settled", "actual_cost": "0.1", "reserved_cost": "0.2"}]
    monkeypatch.setattr(ab, "trial_ledger_entries", AsyncMock(return_value=entries))
    with pytest.raises(ab.ProviderCostUncertaintyError):
        await ab.reconcile_trial_ledger(object(), store, trial, ledger(total="1.1", entries=11), Decimal("1"))
    row = store.rows()[0]
    assert row["complete_cost_usd"] is None and row["ledger_cost_delta_usd"] is None
    assert row["known_ledger_cost_delta_usd"] == "0.1"
    assert row["cost_uncertainty_reason"] == "multiple_possible_billable_attempts_one_ledger_entry"
    assert row["failure_kind"] == "safety" and row["execution_status"] == "failed"
    assert row["metrics"]["answer_correctness"] == 1.0


@pytest.mark.asyncio
async def test_cost_sidecar_preserves_original_failure_and_complete_diagnostics(tmp_path, monkeypatch):
    inputs = inputs_for_store()
    store = ab.AttemptStore(tmp_path, inputs, "manifest")
    trial = inputs["matrix"][0]
    store.begin(trial, ledger())
    result = ab.failure_result(trial, "eval_judge_unavailable", kind="evaluation")
    result["errors"] = [{"code": "eval_judge_unavailable", "type": "EvalScoringError"},
                        {"code": "RuntimeError", "type": "RuntimeError"},
                        {"code": "provider_attempt_cost_uncertain", "type": "ProviderCostUncertaintyError"}]
    result["provider_failure_history"] = ab.provider_failure_history({"calls": []}, {"calls": [
        {"status": "failed:ConnectError", "attempt": 1, "purpose": "eval_metric", "counted": True},
        {"status": "failed:ProviderCostUncertaintyError", "attempt": 2, "purpose": "eval_metric", "counted": False},
    ]})
    result["cost_uncertainty_reason"] = "prior_possible_billable_attempt_shares_single_reservation"
    result["llm_http_attempts"] = [{"ledger_provider_call_id": "logical-call", "http_status": None}]
    store.complete(trial, result)
    raw_path = store.directory(trial) / "result.json"
    before = raw_path.read_bytes()
    entries = [{"provider_call_id": "logical-call", "provider": "openai", "model": "deepseek-v4-flash-0731",
                "currency": "USD", "status": "charged", "actual_cost": "0.1", "reserved_cost": "0.1"}]
    monkeypatch.setattr(ab, "trial_ledger_entries", AsyncMock(return_value=entries))
    with pytest.raises(ab.ProviderCostUncertaintyError):
        await ab.reconcile_trial_ledger(object(), store, trial, ledger(total="1.1", entries=11), Decimal("1"))
    sidecar = ab.read_json(store.directory(trial) / "ledger.json")
    row = store.rows()[0]
    for observed in (sidecar, row):
        assert observed["reason"] == "provider_attempt_cost_uncertain"
        assert observed["first_failure_reason"] == "eval_judge_unavailable"
        assert observed["errors"] == result["errors"]
        assert observed["provider_failure_history"] == result["provider_failure_history"]
        assert observed["complete_cost_usd"] is None and observed["failure_kind"] == "safety"
    assert sidecar["http_cost_coverage"]["status"] == "complete"
    assert raw_path.read_bytes() == before
    assert store.stop_reason() == "ledger_anomaly_requires_review"


def test_rows_cannot_replace_earlier_diagnostics_with_a_partial_cost_sidecar(tmp_path):
    inputs = inputs_for_store()
    store = ab.AttemptStore(tmp_path, inputs, "manifest")
    trial = inputs["matrix"][0]
    store.begin(trial, ledger())
    result = ab.failure_result(trial, "eval_judge_unavailable", kind="evaluation")
    # Repeated observations remain separate; a copied sidecar list must not
    # erase them or duplicate the one copy it carries forward.
    result["errors"] = [{"code": "eval_judge_unavailable"}, {"code": "RuntimeError"}, {"code": "RuntimeError"}]
    result["provider_failure_history"] = ab.provider_failure_history({"calls": []}, {"calls": [
        {"status": "failed:ConnectError", "attempt": 1, "purpose": "eval_metric", "counted": True},
    ]})
    store.complete(trial, result)
    raw_path = store.directory(trial) / "result.json"
    before = raw_path.read_bytes()
    cost_error = {"code": "provider_attempt_cost_uncertain", "source": "ledger"}
    ab.write_json(store.directory(trial) / "ledger.json", {
        **{key: trial[key] for key in ("run_id", "case_id", "profile", "repeat")},
        "manifest_sha256": "manifest", "first_failure_reason": "provider_attempt_cost_uncertain",
        "reason": "provider_attempt_cost_uncertain", "failure_kind": "safety", "complete_cost_usd": None,
        "errors": [result["errors"][0], cost_error], "provider_failure_history": [],
    }, exclusive=True)
    row = store.rows()[0]
    assert row["first_failure_reason"] == "eval_judge_unavailable"
    assert row["errors"] == [*result["errors"], cost_error]
    assert row["provider_failure_history"] == result["provider_failure_history"]
    assert row["failure_kind"] == "safety" and row["reason"] == "provider_attempt_cost_uncertain"
    assert raw_path.read_bytes() == before


@pytest.mark.asyncio
async def test_new_result_records_early_meter_failure_before_terminal_guard(evidence, monkeypatch):
    from app.services import eval_service

    case, _, fixture = evidence
    snapshot = snapshot_of(evidence)
    trial = ab.execution_matrix("failure-history-fixture")[0]
    reports = {"engine": {"calls": [{"status": "completed", "purpose": "chat", "attempt": 1, "counted": True}]},
               "judge": {"calls": [
                   {"status": "completed", "purpose": "eval_metric", "attempt": 1, "counted": True},
                   {"status": "failed:ConnectError", "purpose": "eval_metric", "attempt": 1, "counted": True},
                   {"status": "failed:ProviderCostUncertaintyError", "purpose": "eval_metric", "attempt": 2, "counted": False},
               ]}}
    engine_meter = SimpleNamespace(phase="engine", records=[])
    judge_meter = SimpleNamespace(phase="judge", records=[])

    async def failed_eval(*args, **kwargs):
        kwargs["rag_engine"].engine_meter = engine_meter
        kwargs["rag_engine"].judge_meter = judge_meter
        raise eval_service.EvalScoringError("eval_judge_unavailable", metrics={"faithfulness": 1.0},
                                           details=[{"faithfulness": 1.0}]) from ab.ProviderCostUncertaintyError(
                                               "prior_possible_billable_attempt_shares_single_reservation")

    monkeypatch.setattr(eval_service, "run_eval", failed_eval)
    monkeypatch.setattr(ab, "meter_report", lambda meter: ab.clone(reports[meter.phase]))
    db = SimpleNamespace(scalar=AsyncMock(return_value=None), add=Mock(), commit=AsyncMock(), rollback=AsyncMock())
    dataset = SimpleNamespace(manifest={"dataset_version": "fixture", "dataset_sha256": "d" * 64})
    pacer = ab.make_identity_pacer({})
    manifest = {"base_messages_sha256": {trial["case_id"]: {"A": ab.digest(ab.base_messages(snapshot, trial["profile"]))}}}
    row = await ab.evaluate_trial(db, trial=trial, snapshot=snapshot, case=case, fixture=fixture, dataset=dataset,
                                  runtime={}, pacer=pacer, budget_day_deadline=pacer.clock() + 1000,
                                  secrets=(), manifest=manifest)
    history = row["provider_failure_history"]
    assert [event["error_type"] for event in history] == ["ConnectError", "ProviderCostUncertaintyError"]
    assert [event["sequence"] for event in history] == [1, 2]
    assert [event["meter_call_index"] for event in history] == [2, 3]
    assert [event["counted"] for event in history] == [True, False]
    assert all(event["phase"] == "judge" and event["exception_details"] is None for event in history)
    assert history[0]["source"] == "judge_calls.calls[1].status"
    assert row["first_failure_reason"] == "eval_judge_unavailable"
    assert row["metrics"]["faithfulness"] == 1.0
    assert row["failure_kind"] == "safety"


def test_paid_execution_requires_explicit_flag_before_private_environment(monkeypatch):
    read_private = Mock(side_effect=AssertionError("private environment must not be read"))
    monkeypatch.setattr(ab, "load_private_environment", read_private)
    assert ab.main(["execute-resume"]) == 2
    read_private.assert_not_called()


def test_source_snapshot_checks_runtime_source_content(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    backend = root / "backend"
    output = root / "output/resume-execution/optimization-v3"
    dataset = backend / "evals/fixture"
    history = root / "history.json"
    fixture = root / "fixture.json"
    source_report = root / "historical-report.json"
    paths = [backend / "app/config.py", backend / "scripts/resume_eval.py", backend / "scripts/resume_ab_eval.py",
             backend / "scripts/analyze_resume_ab.py", backend / "tests/test_resume_ab_analysis.py",
             backend / "tests/test_resume_ab_evaluation.py", backend / "pyproject.toml", backend / "uv.lock",
             output / "adoption-policy.json", dataset / "manifest.json", history, fixture, source_report]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture\n")
    monkeypatch.setattr(ab, "ROOT", root)
    monkeypatch.setattr(ab, "BACKEND", backend)
    monkeypatch.setattr(ab, "DEFAULT_OUTPUT", output)
    monkeypatch.setattr(ab, "__file__", str(backend / "scripts/resume_ab_eval.py"))
    inputs = {"source_paths": {"history": str(history.relative_to(root)), "fixture": str(fixture.relative_to(root)),
                               "dataset": str(dataset.relative_to(root))},
              "snapshots": [{"historical_source_report": str(source_report.relative_to(root))}]}
    first = ab.source_hashes(inputs)
    assert "backend/app/config.py" in first
    assert "backend/scripts/analyze_resume_ab.py" in first
    assert "output/resume-execution/optimization-v3/adoption-policy.json" in first
    (backend / "app/config.py").write_text("changed\n")
    assert ab.source_hashes(inputs)["backend/app/config.py"] != first["backend/app/config.py"]
