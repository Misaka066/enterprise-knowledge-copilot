"""Synthetic dataset/harness contracts. Run from a cwd without .env files."""

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.evaluation.resume_dataset import (
    DEFAULT_DATASET,
    ResumeDatasetError,
    load_resume_dataset,
    resolve_case_anchors,
)
from scripts.resume_eval import (
    GROUPS,
    CaseInterrupted,
    HarnessError,
    ObservedEngine,
    configure_isolated_environment,
    daily_limit_for_cumulative_budget,
    group_runtime,
    evaluate_one,
    parse_args,
    plan_run,
    protected_output,
    record_case_result,
    seconds_until_budget_day_end,
    selected_cases,
    summary,
    validate_real_runtime,
    validate_real_pricing,
    embedding_runtime_fingerprint,
    annotate_case_result,
    check_frozen_run,
    finalize_report,
    METRICS_POLICY_VERSION,
    stop_after_case,
    execute_run,
    validate_embedding_reuse,
    validate_run_arguments,
)


def run_args(*extra):
    return parse_args([
        "run", "--test-database-url",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:15468/rag_resume_eval_test",
        "--confirm-new-test-db", "rag_resume_eval_test", *extra,
    ])


def test_inspection_never_imports_application_configuration():
    code = f"""
import sys
sys.path.insert(0, {str(DEFAULT_DATASET.parents[1])!r})
from app.evaluation.resume_dataset import load_resume_dataset
from scripts.resume_eval import main
assert main(['inspect']) == 0
assert 'app.config' not in sys.modules
assert 'sqlalchemy' not in sys.modules
assert 'httpx' not in sys.modules
"""
    result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["counts"]["rag_cases"] == 120
    assert report["contracts"] == {"total": 20, "executed": 0, "status": "pending_behavior_execution"}


def test_dataset_adapter_preserves_split_history_and_frozen_hash():
    dataset = load_resume_dataset()
    assert len(dataset.select("dev")) == 80 and len(dataset.select("holdout")) == 40
    assert any(case.get("history") for case in dataset.select("dev"))
    assert dataset.validation["hashes"]["dataset_sha256"] == dataset.manifest["dataset_sha256"]
    assert not ({doc["document_id"] for doc in dataset.documents if doc["split"] == "dev"}
                & {doc["document_id"] for doc in dataset.documents if doc["split"] == "holdout"})


def test_supplied_dataset_cannot_execute_a_validator_and_tampering_is_rejected(tmp_path):
    shutil.copytree(DEFAULT_DATASET, tmp_path / "dataset")
    root = tmp_path / "dataset"
    (root / "validate.py").write_text("raise RuntimeError('untrusted validator executed')")
    assert load_resume_dataset(root).validation["ok"]
    cases = json.loads((root / "rag_cases.json").read_text())
    cases[0]["expected_answer"] = "tampered"
    (root / "rag_cases.json").write_text(json.dumps(cases))
    with pytest.raises(ResumeDatasetError, match="SHA-256 mismatch"):
        load_resume_dataset(root)


def test_anchor_binding_uses_document_identity_and_never_boundary_as_gold():
    case = {"case_id": "fixture", "expected_outcome": "answer", "evidence_anchors": [
        {"document_id": "doc-a", "quote": "| 5 个工作日 | 直属主管 |"}
    ]}
    chunks = [{"id": "wrong", "document_id": "doc-b", "seq": 0,
               "content": "| 5 个工作日 | 直属主管 |"}]
    with pytest.raises(ResumeDatasetError, match="anchor_not_in_ingested_chunks"):
        resolve_case_anchors(case, chunks)
    chunks.append({"id": "right", "document_id": "doc-a", "seq": 0,
                   "content": "| 5个工作日 | 直属主管 |"})
    ids, mapping = resolve_case_anchors(case, chunks)
    assert ids == ["right"] and mapping[0]["document_id"] == "doc-a"
    refusal = {"expected_outcome": "refusal", "evidence_anchors": [],
               "boundary_anchors": case["evidence_anchors"]}
    assert resolve_case_anchors(refusal, chunks) == ([], [])


def test_group_toggles_are_isolated_and_real_rerank_cannot_be_dev():
    base = {"rerank_provider": "api", "enable_verifier": True, "enable_regenerate": True}
    assert group_runtime(base, "vector")["rerank_provider"] == "none"
    assert group_runtime(base, "hybrid_rerank")["rerank_provider"] == "api"
    off = group_runtime(base, "hybrid_no_verifier")
    assert off["enable_verifier"] is False and off["enable_regenerate"] is True
    assert GROUPS["hybrid_no_regenerate"]["enable_verifier"] is True
    with pytest.raises(HarnessError, match="D_requires_real"):
        validate_run_arguments(run_args("--groups", "hybrid_rerank"))


@pytest.mark.parametrize("url,confirmation", [
    ("postgresql+asyncpg://postgres:postgres@remote.invalid:5432/rag_resume_eval_test", "rag_resume_eval_test"),
    ("postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/production", "production"),
    ("postgresql+asyncpg://postgres:postgres@127.0.0.1:15468/rag_resume_eval_test", "wrong"),
])
def test_run_rejects_unconfirmed_or_non_test_databases_before_connect(url, confirmation):
    args = run_args("--test-database-url", url, "--confirm-new-test-db", confirmation)
    with pytest.raises(HarnessError):
        validate_run_arguments(args)


def test_real_requires_opt_in_budget_and_independent_non_dev_models():
    with pytest.raises(HarnessError, match="explicit_opt_in"):
        validate_run_arguments(run_args("--mode", "real"))
    with pytest.raises(HarnessError, match="finite_positive"):
        validate_run_arguments(run_args("--mode", "real", "--allow-real-providers", "--max-cost-usd", "nan"))
    runtime = {"llm_provider": "openai", "llm_model": "candidate", "embedding_provider": "openai",
               "embedding_model": "embedding", "rerank_provider": "api", "rerank_model": "reranker"}
    with pytest.raises(HarnessError, match="different_model"):
        validate_real_runtime(runtime, {"llm_provider": "openai", "llm_model": "candidate"}, groups=["hybrid"])
    validate_real_runtime(runtime, {"llm_provider": "openai", "llm_model": "judge"}, groups=["hybrid_rerank"])
    with pytest.raises(HarnessError, match="real_embedding"):
        validate_real_runtime({**runtime, "embedding_provider": "dev"},
                              {"llm_provider": "openai", "llm_model": "judge"}, groups=["hybrid"])


def test_non_d_real_groups_do_not_require_a_reranker():
    runtime = {"llm_provider": "openai", "llm_model": "candidate",
               "embedding_provider": "openai", "embedding_model": "embedding",
               "rerank_provider": "none", "rerank_model": ""}
    judge = {"llm_provider": "openai", "llm_model": "judge"}
    validate_real_runtime(runtime, judge, groups=["vector", "hybrid", "hybrid_no_verifier"])
    with pytest.raises(HarnessError, match="real_rerank"):
        validate_real_runtime(runtime, judge, groups=["hybrid_rerank"])


def test_same_model_judging_requires_explicit_opt_in_and_exact_route():
    runtime = {"llm_provider": "openai", "llm_model": "selected-chat",
               "llm_base_url": "https://selected.example/v1",
               "embedding_provider": "openai", "embedding_model": "selected-embedding"}
    judge = {key: runtime[key] for key in ("llm_provider", "llm_model", "llm_base_url")}
    with pytest.raises(HarnessError, match="judge_must_use_a_different_model"):
        validate_real_runtime(runtime, judge, groups=["vector"])
    validate_real_runtime(runtime, judge, groups=["vector"], independent_judge=False)
    with pytest.raises(HarnessError, match="same_model_judge_must_match"):
        validate_real_runtime(runtime, {**judge, "llm_base_url": "https://other.example/v1"},
                              groups=["vector"], independent_judge=False)


def test_embedding_reuse_follows_production_endpoint_and_connection_fingerprint():
    from app.ingestion.base import ParsedDocument
    from app.ingestion.pipeline import _PIPELINE_METADATA_KEY, _pipeline_fingerprints

    runtime = {"embedding_provider": "openai", "embedding_model": "embedding", "embedding_dim": 1024,
               "embedding_base_url": "https://example.invalid/v1?key=synthetic-secret",
               "embedding_connection_id": "connection-a", "enable_llm_contextualizer": False}
    fingerprints = _pipeline_fingerprints(
        version=SimpleNamespace(file_hash="synthetic-hash"), parsed=ParsedDocument(blocks=[]),
        filename="fixture.md", parser_profile="fast", runtime_settings=runtime,
    )
    recorded = {_PIPELINE_METADATA_KEY: {
        "context_fingerprint": fingerprints[2], "embedding_fingerprint": fingerprints[3],
    }}
    chunks = [SimpleNamespace(block_metadata=recorded)]
    assert embedding_runtime_fingerprint(runtime, context_fingerprint=fingerprints[2]) == fingerprints[3]
    validate_embedding_reuse(chunks, runtime)
    for changed in ({"embedding_base_url": "https://other.invalid/v1"},
                    {"embedding_connection_id": "connection-b"}):
        with pytest.raises(HarnessError, match="fingerprint_mismatch"):
            validate_embedding_reuse(chunks, {**runtime, **changed})
    validate_embedding_reuse(chunks, {**runtime, "embedding_api_key": "rotated-synthetic-key"})
    with pytest.raises(HarnessError, match="fingerprint_missing"):
        validate_embedding_reuse([SimpleNamespace(block_metadata={})], runtime)
    serialized = json.dumps({"runtime_fingerprint": embedding_runtime_fingerprint(runtime)})
    assert "synthetic-secret" not in serialized and "example.invalid" not in serialized


def test_overlapping_anchor_returns_equivalent_matches_instead_of_a_first_gold():
    case = {"case_id": "overlap", "expected_outcome": "answer",
            "evidence_anchors": [{"document_id": "doc", "quote": "same evidence"}]}
    chunks = [{"id": key, "document_id": "doc", "seq": index, "content": "same evidence"}
              for index, key in enumerate(("left", "right"))]
    ids, mapping = resolve_case_anchors(case, chunks)
    assert ids == ["left", "right"]
    assert mapping[0]["matching_chunk_ids"] == ["left", "right"]
    assert mapping[0]["match_semantics"] == "any_chunk_satisfies_this_anchor"
    assert "selected_chunk_id" not in mapping[0]


def test_cumulative_budget_survives_new_day_and_stops_before_rollover():
    assert daily_limit_for_cumulative_budget(20, cumulative=17, today=2) == 5
    assert daily_limit_for_cumulative_budget(20, cumulative=17, today=2, current_limit=3) == 3
    with pytest.raises(HarnessError, match="budget_exhausted"):
        daily_limit_for_cumulative_budget(20, cumulative=20, today=0)
    # UTC 15:00 is 23:00 in the ledger's UTC+8 billing day.
    assert seconds_until_budget_day_end(datetime(2026, 9, 6, 15, tzinfo=timezone.utc)) == 3595
    with pytest.raises(HarnessError, match="rollover_too_close"):
        seconds_until_budget_day_end(datetime(2026, 9, 6, 15, 59, 58, tzinfo=timezone.utc))


def test_remote_zero_or_nonfinite_prices_cannot_bypass_cost_limit():
    for amount in (0, float("nan"), float("inf"), -1):
        with pytest.raises(HarnessError, match="positive_pricing"):
            validate_real_pricing({"input_price": amount}, "openai", "llm")
    validate_real_pricing({"request_price": .02}, "api", "rerank")
    validate_real_pricing({"input_price": 0}, "ollama", "llm")


def test_plan_includes_all_repeats_and_costs_and_protects_baselines():
    dataset = load_resume_dataset()
    args = run_args("--max-cases", "8")
    assert plan_run(dataset, args)["planned_executions"] == 96
    args.mode, args.case_cost_reserve_usd, args.ingestion_cost_reserve_usd = "real", .1, 1
    args.max_cost_usd = 5
    with pytest.raises(HarnessError, match="exceed_max_cost"):
        plan_run(dataset, args)
    with pytest.raises(HarnessError, match="protected_evals"):
        protected_output(DEFAULT_DATASET.parent / "baselines")


def test_focused_replay_preserves_dataset_order_and_rejects_unknown_cases():
    dataset = load_resume_dataset()
    args = run_args("--case-ids", "rag-dev-004,rag-dev-003", "--groups", "hybrid", "--repeats", "1")
    assert [row["case_id"] for row in selected_cases(dataset, args)] == ["rag-dev-003", "rag-dev-004"]
    assert plan_run(dataset, args)["planned_executions"] == 2
    with pytest.raises(HarnessError, match="selected_split"):
        selected_cases(dataset, run_args("--case-ids", "missing"))
    with pytest.raises(HarnessError, match="mutually_exclusive"):
        selected_cases(dataset, run_args("--case-ids", "rag-dev-003", "--max-cases", "4"))


def test_summary_keeps_failed_and_unscored_cases_in_denominators():
    rows = [
        {"status": "completed", "metrics": {"recall_at_k": 1.0}, "expected_refusal": False,
         "engine_latency_ms": 10, "case_latency_ms": 20},
        {"status": "completed", "metrics": {"recall_at_k": None}, "expected_refusal": True,
         "semantic_refusal": True, "predicted_refusal": True, "engine_latency_ms": 20, "case_latency_ms": 40},
        {"status": "failed", "metrics": {}, "reason": "timeout", "case_latency_ms": 5000},
        {"status": "not_run", "metrics": {}, "expected_refusal": True},
    ]
    result = summary(rows, 4)
    assert result["planned"] == 4 and result["attempted"] == 3
    assert result["metrics"]["recall_at_k"] == {"mean": 1.0, "scored": 1, "unscored": 3}
    assert result["success_latency_ms"]["case_latency_ms"]["p95"] == 40
    assert result["failure_latency_ms"]["p95"] == 5000
    assert result["refusal"]["recall"] is None
    assert result["refusal"]["precision"] is None
    assert result["refusal"]["coverage"] == 0.25
    assert result["refusal"]["expected_planned"] == 2
    assert result["refusal"]["scored"] == 1 and result["refusal"]["unscored"] == 3
    assert summary([rows[-1]], 1)["refusal"]["recall"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ConnectionError(), asyncio.CancelledError()])
async def test_completed_case_is_checkpointed_before_a_failed_cost_read(tmp_path, monkeypatch, error):
    monkeypatch.setattr("scripts.resume_eval.ledger_cost", AsyncMock(side_effect=error))
    report = {"results": []}
    row = {"case_id": "fixture", "status": "completed", "generated_answer": "saved answer"}
    with pytest.raises(type(error)):
        await record_case_result(object(), report, row, 0.0, tmp_path)
    saved = json.loads((tmp_path / "results.partial.json").read_text())["results"]
    assert saved == report["results"] == [row]
    assert saved[0]["status"] == "completed" and saved[0]["ledger_cost_delta_usd"] is None


@pytest.mark.asyncio
async def test_ledger_rollback_cannot_be_hidden_as_zero_cost(tmp_path, monkeypatch):
    monkeypatch.setattr("scripts.resume_eval.ledger_cost", AsyncMock(return_value=0.1))
    report = {"results": [], "active_case": {"case_id": "fixture"}}
    row = {"case_id": "fixture", "status": "completed"}
    with pytest.raises(HarnessError, match="cumulative_ledger_decreased"):
        await record_case_result(object(), report, row, 0.2, tmp_path)
    saved = json.loads((tmp_path / "results.partial.json").read_text())
    assert "active_case" not in saved
    assert saved["results"][0]["ledger_cost_delta_usd"] is None
    assert saved["results"][0]["ledger_observed_total_usd"] == 0.1


def test_dev_mode_clears_provider_overrides_and_isolates_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delitem(sys.modules, "app.config", raising=False)
    monkeypatch.setattr(os, "environ", {"LLM_PROVIDER": "openai", "LLM_API_KEY": "synthetic-secret", "DEBUG": "true", "EVAL_JUDGE_CONNECTION_ID": "00000000-0000-0000-0000-000000000001"})
    configure_isolated_environment(run_args(), tmp_path)
    assert os.environ["LLM_PROVIDER"] == os.environ["EMBEDDING_PROVIDER"] == "dev"
    assert os.environ["LLM_API_KEY"] == "" and os.environ["DEBUG"] == "true"
    assert os.environ["EVAL_JUDGE_CONNECTION_ID"] == ""
    assert not (Path.cwd() / ".env").exists() and not (Path.cwd().parent / ".env").exists()


def test_run_cannot_reuse_a_preimported_application_config(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "app.config", object())
    with pytest.raises(HarnessError, match="fresh_process"):
        configure_isolated_environment(run_args(), tmp_path)


@pytest.mark.asyncio
async def test_observed_engine_passes_history_and_does_not_generate_a_replacement():
    from app.rag.execution import RagDelta, RagExecutionRequest

    observed = []
    class Engine:
        async def stream(self, request):
            observed.append(request)
            await asyncio.sleep(.001)
            yield RagDelta("synthetic", provisional=True)

    history = [{"role": "user", "content": "prior fixture question"}]
    engine = ObservedEngine(Engine(), history)
    request = RagExecutionRequest(db=SimpleNamespace(), question="follow-up", kb_ids=[], history=[],
                                  memories=[], runtime_settings={})
    events = [event async for event in engine.stream(request)]
    assert observed[0].history == history and request.history == []
    assert len(events) == 1 and events[0].delta == "synthetic"
    assert engine.first_token_ms > 0 and engine.engine_ms >= engine.first_token_ms


@pytest.mark.asyncio
async def test_observed_trace_keeps_drafts_separate_from_final_refusal():
    from app.rag.execution import RagDelta, RagCorrectionStart, RagVerification, RagExecutionRequest

    class Engine:
        async def stream(self, request):
            yield RagDelta("不能。依据 [1]。")
            yield RagVerification(False, "unsupported", "missing_or_invalid_citation", None, 0.1)
            yield RagCorrectionStart("missing_or_invalid_citation")
            yield RagDelta("不能；依据 [1]。")
            yield RagCorrectionStart("missing_or_invalid_citation")
            yield RagDelta("无法基于知识库回答。", provisional=False)

    observed = ObservedEngine(Engine(), [])
    request = RagExecutionRequest(db=None, question="fixture", kb_ids=[], history=[],
                                  memories=[], runtime_settings={})
    events = [event async for event in observed.stream(request)]
    assert len(events) == 6
    assert [draft for draft in observed.drafts if draft] == ["不能。依据 [1]。", "不能；依据 [1]。"]
    assert observed.verifications[0]["reason"] == "missing_or_invalid_citation"


@pytest.mark.asyncio
async def test_cancelled_active_case_is_failed_not_not_run(monkeypatch):
    monkeypatch.setattr("app.services.eval_service.run_eval", AsyncMock(side_effect=asyncio.CancelledError()))
    dataset = load_resume_dataset()
    case = next(row for row in dataset.select("dev") if row["expected_outcome"] == "refusal")
    db = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(expected_chunk_ids=[])),
                         rollback=AsyncMock())
    fixture = {"chunks": [], "knowledge_base_id": "11111111-1111-4111-8111-111111111111"}
    with pytest.raises(CaseInterrupted) as raised:
        await evaluate_one(db, case=case, group="hybrid", repeat=1, fixture=fixture,
                           dataset=dataset, runtime={"rerank_provider": "none"}, args=run_args())
    assert raised.value.result["status"] == "failed"
    assert raised.value.result["reason"] == "CancelledError"
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("budget_deadline", [True, False], ids=["budget", "manual"])
async def test_budget_deadline_marks_real_wrapped_case_cancellation(tmp_path, monkeypatch, budget_deadline):
    from scripts import resume_eval as harness

    timeouts = []
    real_timeout = asyncio.timeout

    def record_timeout(delay):
        timeout = real_timeout(delay)
        timeouts.append(timeout)
        return timeout

    partial_metrics = {"faithfulness": 0.5, "answer_correctness": None}
    partial_detail = {
        **partial_metrics,
        "metric_unscored_reasons": {"answer_correctness": "eval_scoring_cancelled"},
    }

    async def interrupted_judge(*args, rag_engine, **kwargs):
        rag_engine.completed = SimpleNamespace(
            answer="fixture answer [1]", candidates=[SimpleNamespace(chunk_id="fixture-chunk")],
            verification=SimpleNamespace(status="supported", reason="llm_claims_supported",
                                         citations=[SimpleNamespace(chunk_id="fixture-chunk")]),
            route="fixture", execution={"path": "rag", "corrections": 0},
            tool_calls=[], messages=[],
        )
        try:
            if budget_deadline:
                timeouts[0].reschedule(asyncio.get_running_loop().time())
            else:
                asyncio.current_task().cancel()
            await asyncio.sleep(10)
        except asyncio.CancelledError as exc:
            exc.eval_partial_metrics = partial_metrics
            exc.eval_partial_details = [partial_detail]
            raise

    dataset = load_resume_dataset()
    case = next(row for row in dataset.select("dev") if row["expected_outcome"] == "refusal")
    db = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(expected_chunk_ids=[])),
                         rollback=AsyncMock())
    fixture = {"chunks": [], "knowledge_base_id": "11111111-1111-4111-8111-111111111111"}
    args = run_args("--mode", "real", "--groups", "hybrid", "--repeats", "1")
    prior = {"case_id": "fixture-prior", "status": "failed", "metrics": {"answer_correctness": 0.0}}
    checkpoint = {}

    async def checkpoint_run(*unused):
        try:
            return await harness.evaluate_one(
                db, case=case, group="hybrid", repeat=1, fixture=fixture,
                dataset=dataset, runtime={"rerank_provider": "none"}, args=args,
            )
        except harness.CaseInterrupted as exc:
            checkpoint.update(fatal_error_type=type(exc).__name__, results=[prior, exc.result],
                              cost_finalization="interrupted; inspect dedicated database ledger before resuming")
            harness.write_json(tmp_path / "report.json", checkpoint)
            raise

    # Record real Timeout instances without changing asyncio for the test runner.
    monkeypatch.setattr(harness, "asyncio", SimpleNamespace(timeout=record_timeout))
    monkeypatch.setattr(harness, "seconds_until_budget_day_end", lambda: 60)
    monkeypatch.setattr(harness, "run_evaluation", checkpoint_run)
    monkeypatch.setattr("app.services.eval_service.run_eval", interrupted_judge)
    task = asyncio.create_task(harness.execute_run(dataset, args, tmp_path, {}, {}))
    with pytest.raises(harness.CaseInterrupted) as raised:
        await task

    report = json.loads((tmp_path / "report.json").read_text())
    interruption = report.pop("interruption", None)
    assert report == checkpoint
    assert report["fatal_error_type"] == "CaseInterrupted"
    assert report["results"][0] == prior
    row = report["results"][1]
    assert row == raised.value.result
    assert row["status"] == row["execution_status"] == "failed"
    assert row["failure_kind"] == "cancelled" and row["reason"] == "CancelledError"
    assert row["metrics"]["faithfulness"] == 0.5
    assert row["metrics"]["answer_correctness"] is None
    assert row["metric_unscored_reasons"]["answer_correctness"] == "eval_scoring_cancelled"
    assert row["generated_answer"] == "fixture answer [1]"
    assert row["cited_chunk_ids"] == ["fixture-chunk"]
    db.rollback.assert_awaited_once()
    assert timeouts[0].expired() is budget_deadline
    if budget_deadline:
        assert interruption is not None, "expired budget deadline lost after CaseInterrupted wrapping"
        assert interruption["kind"] == "budget_day_boundary"
        assert interruption["timeout_expired"] is True
        assert interruption["budget_date"]
    else:
        assert interruption is None


@pytest.mark.asyncio
async def test_failed_judging_preserves_candidate_answer_and_nested_http_status(monkeypatch):
    import httpx

    async def fail_judge(*args, rag_engine, **kwargs):
        rag_engine.completed = SimpleNamespace(
            answer="fixture answer [1]", candidates=[SimpleNamespace(chunk_id="fixture-chunk")],
            verification=SimpleNamespace(status="supported", reason="llm_claims_supported",
                                         citations=[SimpleNamespace(chunk_id="fixture-chunk")]),
            route="fixture", execution={"path": "rag", "corrections": 0},
            tool_calls=[], messages=[],
        )
        response = httpx.Response(429, request=httpx.Request("POST", "https://fixture.invalid/chat/completions"))
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError("eval_judge_unavailable") from exc

    monkeypatch.setattr("app.services.eval_service.run_eval", fail_judge)
    dataset = load_resume_dataset()
    case = next(row for row in dataset.select("dev") if row["expected_outcome"] == "refusal")
    db = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(expected_chunk_ids=[])),
                         rollback=AsyncMock())
    result = await evaluate_one(
        db, case=case, group="hybrid", repeat=1,
        fixture={"chunks": [], "knowledge_base_id": "11111111-1111-4111-8111-111111111111"},
        dataset=dataset, runtime={"rerank_provider": "none"}, args=run_args(),
    )
    assert result["status"] == "failed" and result["metrics"] == {}
    assert result["generated_answer"] == "fixture answer [1]"
    assert result["cited_chunk_ids"] == ["fixture-chunk"]
    assert result["reason"] == "eval_judge_unavailable" and result["http_status"] == 429
    assert result["failure_phase"] == "judge_or_persistence"


@pytest.mark.asyncio
async def test_case_timeout_preserves_already_computed_scoring_evidence(monkeypatch):
    async def interrupted_judge(*args, rag_engine, **kwargs):
        rag_engine.completed = SimpleNamespace(
            answer="fixture answer [1]", candidates=[SimpleNamespace(chunk_id="fixture-chunk")],
            verification=SimpleNamespace(status="supported", reason="llm_claims_supported",
                                         citations=[SimpleNamespace(chunk_id="fixture-chunk")]),
            route="fixture", execution={"path": "rag", "corrections": 0},
            tool_calls=[], messages=[],
        )
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError as exc:
            exc.eval_partial_metrics = {"faithfulness": 0.5}
            exc.eval_partial_details = [{
                "context_precision": 0.25, "answer_correctness": None,
                "metric_unscored_reasons": {"answer_correctness": "eval_scoring_cancelled"},
            }]
            raise

    monkeypatch.setattr("app.services.eval_service.run_eval", interrupted_judge)
    dataset = load_resume_dataset()
    case = next(row for row in dataset.select("dev") if row["expected_outcome"] == "refusal")
    db = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(expected_chunk_ids=[])),
                         rollback=AsyncMock())
    result = await evaluate_one(
        db, case=case, group="hybrid", repeat=1,
        fixture={"chunks": [], "knowledge_base_id": "11111111-1111-4111-8111-111111111111"},
        dataset=dataset, runtime={"rerank_provider": "none"},
        args=run_args("--case-timeout", "0.01"),
    )
    assert result["status"] == result["execution_status"] == "failed"
    assert result["reason"] == "TimeoutError" and result["failure_kind"] == "evaluation"
    assert result["failure_phase"] == "judge_or_persistence"
    assert result["metrics"]["faithfulness"] == 0.5
    assert result["metrics"]["context_precision"] == 0.25
    assert result["metrics"]["answer_correctness"] is None
    assert result["metric_unscored_reasons"]["answer_correctness"] == "eval_scoring_cancelled"
    assert result["generated_answer"] == "fixture answer [1]"
    assert result["cited_chunk_ids"] == ["fixture-chunk"]
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_incomplete_quality_preserves_scores_without_creating_successful_eval_run(monkeypatch):
    from app.services.eval_service import EvalMetricIncompleteError

    async def incomplete(*args, rag_engine, **kwargs):
        rag_engine.completed = SimpleNamespace(
            answer="未在知识库中找到充分依据。", candidates=[],
            verification=SimpleNamespace(status="unsupported", reason="no_context", citations=[]),
            route="simple", execution={"path": "refused", "corrections": 0},
            tool_calls=[], messages=[],
        )
        raise EvalMetricIncompleteError(
            metrics={"answer_correctness": 0.0, "recall_at_k": 0.0},
            details=[{"answer_correctness": 0.0, "citation_accuracy": None,
                      "metric_unscored_reasons": {"citation_accuracy": "no_valid_citations"}}],
            incomplete=[{"missing": ["citation_accuracy"],
                         "unscored_reasons": {"citation_accuracy": "no_valid_citations"}}],
        )

    monkeypatch.setattr("app.services.eval_service.run_eval", incomplete)
    dataset = load_resume_dataset()
    case = {**next(row for row in dataset.select("dev") if row["expected_outcome"] == "refusal"),
            "expected_outcome": "answer"}
    db = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(expected_chunk_ids=[])),
                         rollback=AsyncMock())
    result = await evaluate_one(
        db, case=case, group="vector", repeat=1,
        fixture={"chunks": [], "knowledge_base_id": "11111111-1111-4111-8111-111111111111"},
        dataset=dataset, runtime={"rerank_provider": "none"}, args=run_args(),
    )
    assert result["status"] == "failed" and "eval_run_id" not in result
    assert result["failure_kind"] == "quality" and result["execution_status"] == "completed"
    assert result["metrics"]["answer_correctness"] == 0.0
    assert result["metrics"]["recall_at_k"] == 0.0
    assert result["metrics"]["citation_accuracy"] is None
    assert result["metric_unscored_reasons"]["citation_accuracy"] == "no_valid_citations"


def test_quality_failures_continue_but_three_execution_faults_and_budget_still_stop():
    args = run_args("--failure-policy", "execution", "--stop-after-consecutive-failures", "3")
    quality = {"status": "failed", "failure_kind": "quality", "reason": "eval_metric_incomplete"}
    streak = 0
    for _ in range(4):
        streak, stop = stop_after_case(quality, streak, args)
        assert streak == 0 and stop is None
    # HTTP 200 with invalid Judge output remains an execution fault.
    invalid_judge = {"status": "failed", "failure_kind": "evaluation",
                     "reason": "eval_judge_invalid_response", "http_status": 200}
    for index in range(3):
        streak, stop = stop_after_case(invalid_judge, streak, args)
        assert (stop == "consecutive_failure_limit") is (index == 2)
    assert stop_after_case({"status": "failed", "failure_kind": "safety",
                            "reason": "model_budget_exhausted"}, 0, args)[1] == "model_budget_exhausted"
    legacy = run_args("--stop-after-consecutive-failures", "3")
    assert stop_after_case(quality, 2, legacy)[1] == "consecutive_failure_limit"
    resumed = run_args("--failure-policy", "execution", "--stop-after-consecutive-failures", "3",
                       "--initial-consecutive-failures", "2")
    assert stop_after_case(invalid_judge, resumed.initial_consecutive_failures, resumed)[1] == "consecutive_failure_limit"
    reset, _ = stop_after_case({"status": "completed"}, 2, resumed)
    assert stop_after_case(invalid_judge, reset, resumed) == (1, None)


def test_unknown_required_metric_loss_is_not_downgraded_to_quality():
    from app.services.eval_service import _validate_strict_judge_outputs, EvalMetricIncompleteError
    from unittest.mock import patch

    with patch("app.services.eval_service.settings.eval_max_cost_usd", 1):
        with pytest.raises(EvalMetricIncompleteError) as raised:
            _validate_strict_judge_outputs(
                metrics={"total_cost": 0.01},
                details=[{"expected_refusal": True, "answer_correctness": None, "answer_relevancy": 0.0}],
            )
    assert not raised.value.quality_only
    assert raised.value.details[0]["answer_correctness"] is None
    assert raised.value.incomplete[0]["unscored_reasons"] == {"answer_correctness": "required_metric_missing", "semantic_refusal": "required_metric_missing"}


@pytest.mark.parametrize("reason", ["verifier_unavailable", "generation_failed", "call_limit_reached", "budget_exhausted"])
def test_engine_fault_overrides_quality_only_strict_missing_metric(reason):
    row = {"status": "failed", "failure_kind": "quality", "reason": "eval_metric_incomplete",
           "verification_reason": reason, "metrics": {"citation_accuracy": None}}
    annotate_case_result(row)
    assert row["status"] == row["execution_status"] == "failed"
    assert row["failure_kind"] == ("safety" if reason == "budget_exhausted" else "infrastructure")
    assert row["reason"] == reason
    assert row["scoring_failure_reason"] == "eval_metric_incomplete"


@pytest.mark.asyncio
@pytest.mark.parametrize("actual_day_boundary", [True, False])
async def test_only_expired_budget_deadline_marks_a_cross_day_resume(tmp_path, monkeypatch, actual_day_boundary):
    from scripts.resume_eval import write_json

    async def run(*args):
        try:
            if actual_day_boundary:
                await asyncio.sleep(10)
            raise TimeoutError("synthetic database timeout")
        except BaseException as exc:
            write_json(tmp_path / "report.json", {"fatal_error_type": type(exc).__name__})
            raise

    monkeypatch.setattr("scripts.resume_eval.run_evaluation", run)
    monkeypatch.setattr("scripts.resume_eval.seconds_until_budget_day_end", lambda: 0.01 if actual_day_boundary else 10)
    with pytest.raises(TimeoutError):
        await execute_run(None, SimpleNamespace(mode="real"), tmp_path, {}, {})
    report = json.loads((tmp_path / "report.json").read_text())
    assert ("interruption" in report) is actual_day_boundary
    if actual_day_boundary:
        assert report["fatal_error_type"] == "CancelledError"
        assert report["interruption"]["timeout_expired"] is True
        assert report["interruption"]["kind"] == "budget_day_boundary"


def test_partial_quality_scores_keep_the_full_denominator_and_failed_gate():
    row = {"case_id": "fixture", "group": "hybrid", "category": "fixture", "status": "failed",
           "failure_kind": "quality", "reason": "eval_metric_incomplete",
           "metrics": {"answer_correctness": 0.0, "citation_accuracy": None, "ndcg_at_k": 1.0},
           "metric_unscored_reasons": {"citation_accuracy": "no_valid_citations"}}
    annotate_case_result(row)
    total = summary([row, {"status": "not_run", "metrics": {}}], 2)
    assert total["metrics"]["answer_correctness"] == {"mean": 0.0, "scored": 1, "unscored": 1}
    assert total["metrics"]["citation_accuracy"] == {"mean": None, "scored": 0, "unscored": 2}
    assert total["execution_completed"] == total["quality_failed"] == 1
    assert total["failed"] == total["not_run"] == 1
    assert total["metrics"]["ndcg_at_k"] == {"mean": 1.0, "scored": 1, "unscored": 1}
    assert total["passage_ndcg_unscored_reasons"] == {"not_run": 1}
    args = run_args("--groups", "hybrid", "--repeats", "1")
    report = {"results": [row], "plan": {"selected_cases": 1, "categories": {"fixture": 1}, "planned_executions": 1}}
    finalize_report(report, args)
    assert report["status"] == "incomplete" and report["execution_status"] == "completed"


def test_changed_frozen_code_is_rejected_before_a_new_paid_case(tmp_path):
    import hashlib
    import uuid
    from scripts.resume_eval import ROOT

    dataset = load_resume_dataset()
    source = "backend/scripts/resume_eval.py"
    freeze = {"run_id": "synthetic-v2", "dataset_sha256": dataset.manifest["dataset_sha256"],
              "metrics_policy_version": METRICS_POLICY_VERSION, "repeats": 1,
              "groups": ["hybrid"], "files": {source: hashlib.sha256((ROOT / source).read_bytes()).hexdigest()},
              "runtime": {"max_generation_context_chunks": 6,
                          "llm_connection_id": "11111111-1111-4111-8111-111111111111"}}
    path = tmp_path / "freeze.json"
    path.write_text(json.dumps(freeze))
    args = run_args("--repeats", "1", "--groups", "hybrid", "--freeze-file", str(path))
    actual = {"max_generation_context_chunks": 6,
              "llm_connection_id": uuid.UUID("11111111-1111-4111-8111-111111111111")}
    assert check_frozen_run(args, dataset, actual)["run_id"] == "synthetic-v2"
    with pytest.raises(HarnessError, match="study_runtime_changed"):
        check_frozen_run(args, dataset, {"max_generation_context_chunks": 8})
    freeze["files"][source] = "0" * 64
    path.write_text(json.dumps(freeze))
    with pytest.raises(HarnessError, match="study_source_changed"):
        check_frozen_run(args, dataset)
