"""Frozen, resumable 64-trial answer-profile comparison on synthetic evidence.

``prepare`` and ``inspect`` are offline and do not import application settings.
``freeze`` audits the existing synthetic database without provider calls. Only
``execute-resume --allow-paid`` may run models. It never ingests, retries a
started trial, changes a profile, or creates a second study automatically.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit
import uuid


BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.evaluation.resume_dataset import (  # noqa: E402
    DEFAULT_DATASET,
    load_resume_dataset,
    resolve_case_anchors,
)
from app.providers.base import ProviderRequestNotSentError  # noqa: E402
from scripts.resume_eval import (  # noqa: E402
    METRIC_KEYS,
    METRICS_POLICY_VERSION,
    SAFETY_FAILURE_REASONS,
    CaseInterrupted,
    ObservedEngine,
    annotate_case_result,
    apply_scoring_evidence,
    daily_limit_for_cumulative_budget,
    meter_report,
    summary,
)


DEFAULT_OUTPUT = ROOT / "output/resume-execution/optimization-v3"
DEFAULT_HISTORY = ROOT / "output/resume-execution/optimization-v2/generation/study-summary.json"
DEFAULT_FIXTURE = ROOT / "output/resume-execution/selected-provider/dev-comparison/fixture.json"
PRIVATE_ENV = ROOT / ".runtime/resume-execution/selected-provider-env.json"
SHARED_LOCK = ROOT / ".runtime/resume-execution/paid-study.lock"
DATABASE = "rag_resume_selected_test"
TARGET = {"host": "127.0.0.1", "port": 15468, "database": DATABASE}
PROFILES = {"A": "baseline-v3", "B": "candidate-v4"}
CASE_GROUPS = {
    "fault": (15, 19, 44, 53, 54, 60, 68, 80),
    "normal": (1, 3, 32, 77),
    "refusal": (5, 22, 39, 63),
}
CASE_IDS = tuple(sorted(f"rag-dev-{number:03d}" for values in CASE_GROUPS.values() for number in values))
FIRST_CASES = ("rag-dev-001", "rag-dev-005", "rag-dev-019", "rag-dev-060")
MAXIMUM_TRIALS = 64
CASE_TIMEOUT_SECONDS = 900.0
SPACING_SECONDS = 15.0
COOLDOWN_SECONDS = 60.0
MAXIMUM_USD = Decimal("20")
HISTORICAL_RETURNED_MODELS = ("deepseek-v4-flash-0731", "deepseek-v4-flash-ga-260731")
KNOWN_FLOOR_USD = Decimal("0.9640556680")
CASE_ADMISSION_USD = Decimal("0.05")
SHANGHAI = timezone(timedelta(hours=8))
SCHEMA_VERSION = 3
REPLAY_SCOPE = "retrieval_replay"
POLICY = {
    "case_timeout_seconds": CASE_TIMEOUT_SECONDS,
    "llm_min_interval_seconds": SPACING_SECONDS,
    "llm_429_cooldown_seconds": COOLDOWN_SECONDS,
    "maximum_trial_starts": MAXIMUM_TRIALS,
    "maximum_cumulative_usd": str(MAXIMUM_USD),
    "case_admission_estimate_usd": str(CASE_ADMISSION_USD),
    "max_prompt_tokens": 6000,
    "max_generation_context_chunks": 6,
    "stop_after_consecutive_execution_or_scoring_failures": 3,
    "initial_consecutive_failures": 0,
    "quality_only_failure_resets_execution_streak": True,
    "started_trial_consumed_on_error_or_cancellation": True,
    "first_eight_are_part_of_64": True,
    "first_eight_gate": "infrastructure_identity_ledger_only",
    "judge_mode": "same-model",
    "independent_judge": False,
    "retrieval_scope": REPLAY_SCOPE,
    "latency_is_live_retrieval_or_client_slo": False,
    "provider_retries": "unchanged_application_policy",
    "requested_model": "deepseek-v4-flash-0731",
    "historically_allowed_returned_model_identifiers": list(HISTORICAL_RETURNED_MODELS),
    "returned_model_identity_limit": "route_identifiers_do_not_prove_identical_model_weights",
    "uncovered_http_attempt_cost": "sticky_stop; complete_cost_null; known_ledger_cost_separate",
    "retry_cost_admission": "same_reservation_retry_requires_prior_explicit_429_rejection_without_usage",
    "budget_day_rollover": "stop_before_boundary_then_explicit_resume_only",
}
RUNTIME_KEYS = (
    "llm_provider", "llm_model", "llm_base_url", "llm_connection_id", "llm_max_output_tokens",
    "llm_pricing_mode", "llm_input_cost_per_million", "llm_output_cost_per_million",
    "embedding_provider", "embedding_model", "embedding_dim", "embedding_base_url",
    "embedding_connection_id", "rerank_provider", "rerank_model", "rerank_top_k", "vector_top_k",
    "keyword_top_k", "rrf_k", "enable_verifier", "enable_regenerate", "enable_query_rewrite",
    "enable_llm_contextualizer", "enable_agentic", "enable_graphrag", "graph_auto_build",
    "max_prompt_tokens", "max_generation_context_chunks", "parser_profile",
    "provider_resilience_enabled",
)
SETTINGS_KEYS = (
    "provider_retry_attempts", "provider_retry_base_seconds", "provider_retry_max_seconds",
    "provider_circuit_failure_threshold", "provider_circuit_window_seconds",
    "provider_circuit_open_seconds", "provider_circuit_max_open_seconds",
    "eval_judge_retry_attempts", "eval_judge_retry_base_seconds", "eval_judge_retry_max_seconds",
    "eval_max_cost_usd",
)


class StudyError(ValueError):
    """Stable, credential-free failure code suitable for saved audit records."""


class ProviderIdentityError(RuntimeError):
    # RuntimeError deliberately propagates through the pacer's bounded SSE
    # parser, which catches ValueError only to discard malformed JSON lines.
    code = "provider_returned_model_identity_mismatch"


class ProviderCostUncertaintyError(ProviderRequestNotSentError):
    code = "provider_attempt_cost_uncertain"

    def __init__(self, reason: str):
        super().__init__(self.code)
        self.reason = reason


def explicit_unbilled_rejection(record: dict) -> bool:
    """A rate-limit error response is distinct from a lost model response."""
    usage = record.get("usage") or {}
    return (record.get("http_status") == 429 and bool(record.get("provider_error"))
            and not record.get("error_response_has_completion")
            and not record.get("answer_chars") and not record.get("reasoning_chars")
            and not record.get("error_response_usage_invalid")
            and not any(isinstance(value, (int, float)) and value > 0 for value in usage.values()))


def guard_retry_reservation(records: list[dict], reservation: dict) -> None:
    call_id = str(reservation["provider_call_id"])
    previous = [record for record in records if record.get("ledger_provider_call_id") == call_id]
    if any(not explicit_unbilled_rejection(record) for record in previous):
        raise ProviderCostUncertaintyError("prior_possible_billable_attempt_shares_single_reservation")


def http_cost_coverage(records: list[dict], entries: list[dict]) -> dict:
    """Count potentially billed HTTP attempts per conservative ledger charge."""
    by_call = {str(entry["provider_call_id"]): entry for entry in entries}
    groups: dict[str, list[dict]] = {}
    failures = []
    for index, record in enumerate(records):
        call_id = record.get("ledger_provider_call_id")
        if not call_id or call_id not in by_call:
            failures.append({"code": "http_attempt_has_no_ledger_identity", "http_attempt_index": index})
        else:
            groups.setdefault(call_id, []).append(record)
    covered = 0
    for call_id, attempts in groups.items():
        entry = by_call[call_id]
        possible = [record for record in attempts if not explicit_unbilled_rejection(record)]
        if len(possible) > 1:
            failures.append({"code": "multiple_possible_billable_attempts_one_ledger_entry",
                             "provider_call_id": call_id, "possible_billable_attempts": len(possible)})
            continue
        if entry.get("status") not in {"charged", "settled"}:
            failures.append({"code": "http_attempt_ledger_not_settled", "provider_call_id": call_id})
            continue
        uncertain_response = possible and (possible[0].get("http_status") is None
                                          or possible[0]["http_status"] >= 400)
        if uncertain_response and not (entry.get("status") == "charged"
                                       and amount(entry["actual_cost"]) >= amount(entry["reserved_cost"])):
            failures.append({"code": "unknown_response_not_conservatively_charged", "provider_call_id": call_id})
            continue
        covered += len(attempts)
    return {"status": "complete" if not failures else "uncertain", "http_attempts": len(records),
            "covered_http_attempts": covered, "explicit_429_rejections": sum(explicit_unbilled_rejection(row) for row in records),
            "logical_calls_with_http_evidence": len(groups), "ledger_entries": len(entries),
            "failures": failures, "scope": "internal_conservative_accounting_not_supplier_invoice"}


def validate_returned_model(record: dict) -> None:
    if record.get("returned_model") not in {None, *HISTORICAL_RETURNED_MODELS}:
        record["identity_failure"] = ProviderIdentityError.code
        raise ProviderIdentityError(ProviderIdentityError.code)


def make_identity_pacer(routes: dict, *, secrets: tuple[str, ...] = (), checkpoint=None,
                        clock=time.perf_counter, sleep=asyncio.sleep):
    """A verifier's graceful degradation cannot clear a fatal HTTP identity error."""
    from app.evaluation.provider_pacing import EvaluationRequestPacer

    class IdentityPacer(EvaluationRequestPacer):
        fatal_identity_error: str | None = None
        fatal_cost_error: str | None = None

        def raise_if_failed(self):
            if self.fatal_identity_error:
                raise ProviderIdentityError(self.fatal_identity_error)
            if self.fatal_cost_error:
                raise ProviderCostUncertaintyError(self.fatal_cost_error)

        async def before_request(self, request):
            self.raise_if_failed()
            await super().before_request(request)

        def _response_metadata(self, record, body):
            before = (record.get("returned_model"), record.get("finish_reason"), digest(record.get("usage")))
            super()._response_metadata(record, body)
            try:
                validate_returned_model(record)
            except ProviderIdentityError as exc:
                self.fatal_identity_error = exc.code
                raise
            finally:
                after = (record.get("returned_model"), record.get("finish_reason"), digest(record.get("usage")))
                if checkpoint is not None and (before != after or record.get("identity_failure")):
                    checkpoint()

    return IdentityPacer(routes, interval_seconds=SPACING_SECONDS, cooldown_seconds=COOLDOWN_SECONDS,
                         secrets=secrets, clock=clock, sleep=sleep)


def apply_identity_failure(result: dict, records: list[dict]) -> None:
    failure = next((record.get("identity_failure") for record in records if record.get("identity_failure")), None)
    if failure:
        if result.get("reason") and result["reason"] != failure:
            result.setdefault("prior_result_reason", result["reason"])
        result.update(status="failed", execution_status="failed", quality_status="unscored_or_partial",
                      failure_kind="safety", reason=failure, identity_failure_reason=failure)
        result.setdefault("first_failure_reason", failure)
        errors = result.setdefault("errors", [])
        if not any(error.get("code") == failure for error in errors):
            errors.append({"code": failure, "source": "sticky_http_identity_guard"})


def apply_cost_uncertainty(result: dict, reason: str) -> None:
    if result.get("reason") and result["reason"] != ProviderCostUncertaintyError.code:
        result.setdefault("prior_result_reason", result["reason"])
    result.update(status="failed", execution_status="failed", quality_status="unscored_or_partial",
                  failure_kind="safety", reason=ProviderCostUncertaintyError.code,
                  cost_uncertainty_reason=reason, complete_cost_usd=None, ledger_cost_delta_usd=None)
    result.setdefault("first_failure_reason", ProviderCostUncertaintyError.code)
    errors = result.setdefault("errors", [])
    if not any(error.get("code") == ProviderCostUncertaintyError.code for error in errors):
        errors.append({"code": ProviderCostUncertaintyError.code, "reason": reason,
                       "source": "http_attempt_ledger_coverage_guard"})


def require(condition: bool, code: str) -> None:
    if not condition:
        raise StudyError(code)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False, default=str).encode()


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def clone(value: Any) -> Any:
    return json.loads(canonical(value))


def _merge_diagnostic_records(original: list[dict], later: list[dict]) -> list[dict]:
    """Retain original order/multiplicity without duplicating a sidecar copy."""
    records = clone(original)
    copied = Counter(digest(record) for record in original)
    for record in later:
        identity = digest(record)
        if copied[identity]:
            copied[identity] -= 1
        else:
            records.append(clone(record))
    return records


def merge_trial_observation(result: dict, observation: dict) -> dict:
    """Ledger status may refine an outcome, but cannot replace earlier failures."""
    merged = {**result, **observation}
    for key in ("first_failure_reason", "prior_result_reason"):
        if result.get(key) is not None:
            merged[key] = result[key]
    for key in ("errors", "provider_failure_history"):
        if key in result or key in observation:
            merged[key] = _merge_diagnostic_records(result.get(key, []), observation.get(key, []))
    return merged


def provider_failure_history(engine_calls: dict, judge_calls: dict) -> list[dict]:
    """Keep observed failure types in engine-then-Judge meter record order.

    The meter does not retain underlying exception details or transport traces.
    Do not reconstruct either from a class name, including ConnectError.
    """
    history = []
    for phase, report in (("engine", engine_calls), ("judge", judge_calls)):
        for index, call in enumerate(report.get("calls", []), 1):
            status = call.get("status")
            if not isinstance(status, str) or not status.startswith("failed:"):
                continue
            history.append({
                "sequence": len(history) + 1, "phase": phase, "meter_call_index": index,
                "attempt": call.get("attempt"), "purpose": call.get("purpose"),
                "status": status, "error_type": status.removeprefix("failed:"),
                "counted": call.get("counted"), "source": f"{phase}_calls.calls[{index - 1}].status",
                "exception_details": None,
                "exception_details_unavailable_reason": "execution_meter_records_exception_type_only",
            })
    return history


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any, *, exclusive: bool = False) -> None:
    """Fsync checkpoints before a provider call can be admitted."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False, default=str) + "\n"
    if exclusive:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
    else:
        descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def amount(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise StudyError("invalid_money_value") from None
    require(result.is_finite() and result >= 0, "invalid_money_value")
    return result


def output_path(path: Path) -> Path:
    path = path.resolve()
    require(path.is_relative_to(ROOT / "output/resume-execution/optimization-v3"),
            "new_study_output_must_stay_in_optimization_v3")
    return path


def safe_endpoint(value: Any) -> str:
    require(isinstance(value, str), "invalid_provider_endpoint")
    endpoint = urlsplit(value)
    require(endpoint.scheme == "https" and bool(endpoint.hostname) and not endpoint.username
            and not endpoint.password and not endpoint.query and not endpoint.fragment,
            "unsafe_or_non_https_provider_endpoint")
    return value.rstrip("/")


def execution_matrix(run_id: str) -> list[dict]:
    require(bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,70}", run_id)), "invalid_run_id")
    first = [*FIRST_CASES, *(case_id for case_id in CASE_IDS if case_id not in FIRST_CASES)]
    rows = []
    for repeat, case_ids, labels in ((1, first, ("A", "B")), (2, list(reversed(first)), ("B", "A"))):
        for case_id in case_ids:
            for label in labels:
                rows.append({"ordinal": len(rows) + 1, "run_id": run_id, "case_id": case_id,
                             "profile": PROFILES[label], "label": label, "repeat": repeat})
    return rows


def trial_key(trial: dict) -> tuple[str, str, str, int]:
    return tuple(trial[key] for key in ("run_id", "case_id", "profile", "repeat"))


def request_identity(trial: dict) -> str:
    result = ":".join(map(str, trial_key(trial)))
    require(len(result) <= 128, "trial_request_identity_too_long")
    return result


def _packed_parts(message: dict, question: str, count: int) -> tuple[str, list[dict]]:
    require(isinstance(message, dict) and message.get("role") == "user"
            and isinstance(message.get("content"), str), "historical_user_message_missing")
    content = message["content"]
    suffix = "\n\n用户问题:\n" + question
    require(content.startswith("知识库片段:\n") and content.endswith(suffix),
            "historical_original_question_changed")
    block = content[len("知识库片段:\n"):-len(suffix)]
    # Number markers are emitted on their own lines by build_context_block.
    pieces = re.split(r"(?:^|\n\n)\[(\d+)\]\n", block)
    require(pieces[0] == "" and len(pieces) == 1 + count * 2, "historical_citation_numbering_invalid")
    parsed = []
    for number in range(1, count + 1):
        require(pieces[2 * number - 1] == str(number), "historical_citation_numbering_invalid")
        header, marker, text = pieces[2 * number].partition("内容: ")
        require(bool(marker), "historical_context_content_missing")
        metadata = {"heading_path": "", "page_from": 0, "page_to": 0}
        for line in header.splitlines():
            if line.startswith("标题: "):
                metadata["heading_path"] = line.removeprefix("标题: ")
            elif line.startswith("页码: "):
                pages = line.removeprefix("页码: ").split("-", 1)
                require(all(value.isdigit() for value in pages), "historical_page_metadata_invalid")
                metadata.update(page_from=int(pages[0]), page_to=int(pages[-1]))
            else:
                require(not line, "historical_context_metadata_unrecognized")
        parsed.append({**metadata, "content": text})
    return block, parsed


def rendered_user_message(generation: dict) -> dict:
    """Rebuild from question and packed evidence, then compare the historic hash."""
    blocks = []
    for number, candidate in enumerate(generation["candidates"], 1):
        lines = [f"[{number}]"]
        if candidate["heading_path"]:
            lines.append("标题: " + candidate["heading_path"])
        if candidate["page_from"]:
            page = str(candidate["page_from"])
            if candidate["page_to"] and candidate["page_to"] != candidate["page_from"]:
                page += "-" + str(candidate["page_to"])
            lines.append("页码: " + page)
        lines.append("内容: " + candidate["content"])
        blocks.append("\n".join(lines))
    return {"role": "user", "content": "知识库片段:\n" + "\n\n".join(blocks)
            + "\n\n用户问题:\n" + generation["question"]}


def build_replay_snapshot(case: dict, historical: dict, fixture: dict) -> dict:
    """Whitelist evidence/history; gold, old drafts and feedback never enter it."""
    require(historical.get("case_id") == case["case_id"] and historical.get("group") == "hybrid"
            and historical.get("repeat") == 1, "historical_trial_identity_mismatch")
    messages = historical.get("generation_trace", {}).get("messages")
    require(isinstance(messages, list) and len(messages) >= 2, "historical_messages_missing")
    history = [{"role": item["role"], "content": item["content"]}
               for item in case.get("history", [])]
    require(all(item["role"] in {"user", "assistant"} and isinstance(item["content"], str)
                for item in history), "invalid_original_history")
    require(messages[1:1 + len(history)] == history, "historical_original_history_mismatch")
    removed = messages[1 + len(history):-1]
    require(all(item.get("role") == "user" and "previous_draft" in item.get("content", "")
                for item in removed), "unexpected_historical_non_history_message")
    ids = historical.get("retrieved_chunk_ids")
    require(isinstance(ids, list) and len(ids) == 6 and len(set(ids)) == 6,
            "historical_six_unique_chunks_required")
    block, packed = _packed_parts(messages[-1], case["question"], len(ids))
    chunks = {item["id"]: item for item in fixture["chunks"]}
    candidates = []
    for chunk_id, visible in zip(ids, packed, strict=True):
        require(chunk_id in chunks, "historical_chunk_not_in_fixture")
        source = chunks[chunk_id]
        require(source["content"] == visible["content"], "historical_chunk_content_changed_or_clipped")
        document = fixture["documents"][source["document_id"]]
        candidates.append({
            "chunk_id": chunk_id, "document_id": document["document_id"],
            "document_version_id": document["version_id"],
            "knowledge_base_id": fixture["knowledge_base_id"], "seq": source["seq"],
            **visible,
            # Historical scores were not preserved in the summary. They are
            # never used for replay ordering or reported as a new retrieval.
            "score": 0.0, "rerank_score": 0.0, "vector_score": 0.0,
            "keyword_score": 0.0, "fusion_score": 0.0,
            "block_type": "text", "asset_id": None, "source_ref": "",
            "parser_name": "native", "parse_confidence": 1.0, "bbox": None,
        })
    generation = {"question": case["question"], "history": history,
                  "user_message": clone(messages[-1]), "candidates": candidates}
    return {
        "case_id": case["case_id"], "generation": generation,
        "generation_sha256": digest(generation), "context_sha256": digest(block),
        "original_user_message_sha256": digest(messages[-1]), "history_sha256": digest(history),
        "candidate_order_sha256": digest(ids), "historical_row_sha256": digest(historical),
        "historical_source_report": historical.get("source_report"),
        "excluded_old_feedback_messages": len(removed),
        "historical_retrieval_scores": None,
        "historical_retrieval_scores_reason": "not_retained_in_historical_summary",
        "internal_candidate_score_fields": "synthetic_placeholder; never_measured_or_reported_as_retrieval_scores",
        "metadata_source": "saved_fixture_ids_and_exact_historical_model_visible_metadata",
        "scope": REPLAY_SCOPE,
    }


def verify_snapshot(snapshot: dict) -> None:
    generation = snapshot["generation"]
    require(set(generation) == {"question", "history", "user_message", "candidates"},
            "generation_snapshot_has_unapproved_fields")
    require(digest(generation) == snapshot["generation_sha256"], "replay_generation_snapshot_changed")
    require(rendered_user_message(generation) == generation["user_message"], "reconstructed_historical_user_message_mismatch")
    block, parsed = _packed_parts(generation["user_message"], generation["question"], len(generation["candidates"]))
    require(digest(block) == snapshot["context_sha256"]
            and digest(generation["user_message"]) == snapshot["original_user_message_sha256"]
            and digest(generation["history"]) == snapshot["history_sha256"]
            and digest([item["chunk_id"] for item in generation["candidates"]]) == snapshot["candidate_order_sha256"],
            "replay_message_or_citation_identity_changed")
    for candidate, visible in zip(generation["candidates"], parsed, strict=True):
        require(all(candidate[key] == value for key, value in visible.items()),
                "replay_candidate_and_visible_evidence_mismatch")


def prepare_inputs(*, output: Path, run_id: str, history_path: Path = DEFAULT_HISTORY,
                   fixture_path: Path = DEFAULT_FIXTURE, dataset_path: Path = DEFAULT_DATASET) -> dict:
    output = output_path(output)
    require(not (output / "inputs.json").exists() and not (output / "freeze.json").exists(),
            "prepared_inputs_already_exist")
    dataset = load_resume_dataset(dataset_path)
    historical = read_json(history_path)
    fixture = read_json(fixture_path)
    require(historical.get("planned") == 480 and len(historical.get("results", [])) == 480,
            "historical_480_trial_summary_required")
    require(fixture.get("target") == TARGET and fixture.get("split") == "dev"
            and fixture.get("state") == "ready" and fixture.get("mode") == "real"
            and fixture.get("dataset_sha256") == dataset.manifest["dataset_sha256"],
            "synthetic_fixture_identity_mismatch")
    selected = {case["case_id"]: case for case in dataset.select("dev") if case["case_id"] in CASE_IDS}
    require(set(selected) == set(CASE_IDS), "fixed_sixteen_cases_missing")
    snapshots = []
    for case_id in CASE_IDS:
        matches = [row for row in historical["results"] if row.get("case_id") == case_id
                   and row.get("group") == "hybrid" and row.get("repeat") == 1]
        require(len(matches) == 1, "historical_hybrid_trial_not_unique")
        resolve_case_anchors(selected[case_id], fixture["chunks"])
        snapshot = build_replay_snapshot(selected[case_id], matches[0], fixture)
        report_path = (ROOT / matches[0].get("source_report", "")).resolve()
        require(report_path.is_relative_to(ROOT / "output/resume-execution/optimization-v2")
                and report_path.is_file(), "historical_source_report_missing")
        report = read_json(report_path)
        original_rows = [row for row in report["results"] if row.get("case_id") == case_id
                         and row.get("group") == "hybrid" and row.get("repeat") == 1]
        require(len(original_rows) == 1, "historical_source_report_trial_not_unique")
        require({**original_rows[0], "split": report["plan"]["split"],
                 "source_report": matches[0]["source_report"]} == matches[0],
                "historical_summary_and_primary_report_mismatch")
        snapshot["historical_source_report_sha256"] = file_digest(report_path)
        snapshot["historical_primary_row_sha256"] = digest(original_rows[0])
        snapshots.append(snapshot)
    paths = {"history": history_path, "fixture": fixture_path, "dataset": dataset_path}
    require(all(path.resolve().is_relative_to(ROOT) for path in paths.values()), "input_outside_workspace")
    result = {
        "schema_version": SCHEMA_VERSION, "run_id": run_id, "prepared_at": now(),
        "dataset_sha256": dataset.manifest["dataset_sha256"], "target": TARGET,
        "source_paths": {key: str(path.resolve().relative_to(ROOT)) for key, path in paths.items()},
        "historical_summary_sha256": file_digest(history_path), "fixture_sha256": file_digest(fixture_path),
        "matrix": execution_matrix(run_id), "policy": POLICY,
        "case_groups": {key: [f"rag-dev-{number:03d}" for number in values]
                        for key, values in CASE_GROUPS.items()},
        "case_metadata": {case_id: {"category": case["category"],
                          "expected_refusal": case["expected_outcome"] == "refusal"}
                          for case_id, case in selected.items()},
        "snapshots": snapshots,
        "known_ledger_floor_usd": str(max(KNOWN_FLOOR_USD, amount(historical["known_ledger_floor_usd"]))),
        "model_calls_during_preparation": 0,
    }
    write_json(output / "inputs.json", result, exclusive=True)
    return result


def verify_inputs(inputs: dict, *, root: Path = ROOT) -> None:
    require(inputs.get("schema_version") == SCHEMA_VERSION and inputs.get("policy") == POLICY
            and inputs.get("target") == TARGET, "prepared_study_policy_changed")
    require(inputs.get("matrix") == execution_matrix(inputs["run_id"]), "execution_matrix_changed")
    require([snapshot["case_id"] for snapshot in inputs["snapshots"]] == list(CASE_IDS),
            "fixed_case_snapshot_matrix_changed")
    for snapshot in inputs["snapshots"]:
        verify_snapshot(snapshot)
        path = (root / snapshot["historical_source_report"]).resolve()
        require(path.is_relative_to(root) and path.is_file()
                and file_digest(path) == snapshot["historical_source_report_sha256"],
                "historical_source_report_changed")
    for key, expected_key in (("history", "historical_summary_sha256"), ("fixture", "fixture_sha256")):
        path = (root / inputs["source_paths"][key]).resolve()
        require(path.is_relative_to(root) and path.is_file() and file_digest(path) == inputs[expected_key],
                "historical_inputs_changed")


def source_hashes(inputs: dict) -> dict[str, str]:
    paths = [path for path in (BACKEND / "app").rglob("*") if path.is_file()
             and path.suffix in {".py", ".json"} and "__pycache__" not in path.parts]
    paths += [Path(__file__), BACKEND / "scripts/resume_eval.py", BACKEND / "pyproject.toml", BACKEND / "uv.lock"]
    paths += [BACKEND / "scripts/analyze_resume_ab.py", BACKEND / "tests/test_resume_ab_analysis.py",
              BACKEND / "tests/test_resume_ab_evaluation.py", DEFAULT_OUTPUT / "adoption-policy.json"]
    require(all(path.is_file() for path in paths), "required_reviewed_source_or_adoption_policy_missing")
    paths += [path for path in (ROOT / inputs["source_paths"]["dataset"]).rglob("*")
              if path.is_file() and "__pycache__" not in path.parts]
    paths += [ROOT / inputs["source_paths"][key] for key in ("history", "fixture")]
    paths += [ROOT / snapshot["historical_source_report"] for snapshot in inputs["snapshots"]]
    return {str(path.relative_to(ROOT)): file_digest(path) for path in sorted(set(paths))}


def verify_freeze(output: Path, *, root: Path = ROOT) -> tuple[dict, dict, str]:
    manifest = read_json(output / "freeze.json")
    inputs = read_json(output / "inputs.json")
    verify_inputs(inputs, root=root)
    require(manifest.get("schema_version") == SCHEMA_VERSION
            and manifest.get("run_id") == inputs["run_id"]
            and manifest.get("inputs_sha256") == file_digest(output / "inputs.json")
            and manifest.get("policy") == POLICY
            and manifest.get("matrix_sha256") == digest(inputs["matrix"])
            and manifest.get("metrics_policy_version") == METRICS_POLICY_VERSION,
            "frozen_study_identity_changed")
    require(bool(manifest.get("files")), "frozen_source_set_empty")
    for relative, expected in manifest["files"].items():
        path = (root / relative).resolve()
        require(path.is_relative_to(root) and path.is_file() and file_digest(path) == expected,
                "frozen_source_changed")
    return manifest, inputs, file_digest(output / "freeze.json")


@contextmanager
def paid_study_lock(path: Path = SHARED_LOCK):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StudyError("another_paid_study_holds_shared_lock") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def load_private_environment(path: Path = PRIVATE_ENV) -> dict[str, str]:
    require(not path.is_symlink() and path.stat().st_mode & 0o077 == 0, "private_environment_permissions")
    env = read_json(path)
    require(isinstance(env, dict) and all(isinstance(key, str) and isinstance(value, str)
                                         for key, value in env.items()), "invalid_private_environment")
    target = urlsplit(env.get("DATABASE_URL", ""))
    require(target.scheme == "postgresql+asyncpg" and target.hostname == TARGET["host"]
            and target.port == TARGET["port"] and target.path == "/" + DATABASE
            and not target.query and not target.fragment, "wrong_synthetic_database")
    require(env.get("LLM_PROVIDER") == "openai" and env.get("LLM_MODEL") == "deepseek-v4-flash-0731"
            and env.get("EMBEDDING_MODEL") == "qwen3.7-text-embedding-flash", "wrong_selected_models")
    safe_endpoint(env.get("LLM_BASE_URL"))
    safe_endpoint(env.get("EMBEDDING_BASE_URL"))
    return env


@contextmanager
def isolated_environment(private: dict[str, str], output: Path):
    require("app.config" not in sys.modules, "fresh_process_required_before_application_configuration")
    original_env = dict(os.environ)
    original_cwd = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="resume-ab-config-") as temporary:
        isolated = Path(temporary) / "cwd"
        isolated.mkdir()
        # An inherited .env or ambient provider variable must not become part
        # of a frozen study. Only the reviewed private environment is loaded.
        os.environ.clear()
        os.environ.update({key: value for key, value in original_env.items()
                           if key in {"PATH", "HOME", "LANG", "TMPDIR", "SYSTEMROOT"}})
        os.environ.update(private)
        os.environ.update({"ENVIRONMENT": "development", "DEBUG": "true",
                           "ENABLE_AGENTIC": "false", "ENABLE_GRAPHRAG": "false",
                           "GRAPH_AUTO_BUILD": "false", "ENABLE_LLM_CONTEXTUALIZER": "false",
                           "UPLOAD_DIR": str(output / "unused-uploads"),
                           "MAX_DAILY_MODEL_COST": str(MAXIMUM_USD), "EVAL_MAX_COST_USD": str(MAXIMUM_USD),
                           "PYTHONDONTWRITEBYTECODE": "1"})
        os.chdir(isolated)
        try:
            yield
        finally:
            os.chdir(original_cwd)
            os.environ.clear()
            os.environ.update(original_env)


def ledger_guard(snapshot: dict, *, known_floor: Decimal, admission: Decimal = Decimal(0),
                 previous: dict | None = None) -> None:
    require(snapshot.get("database") == DATABASE, "connected_database_identity_mismatch")
    require(not snapshot.get("guard_failures"), "ledger_reconciliation_failed")
    actual, outstanding, cumulative = (amount(snapshot.get(key)) for key in
                                      ("actual_usd", "outstanding_usd", "cumulative_usd"))
    require(actual + outstanding == cumulative, "ledger_total_inconsistent")
    require(cumulative >= known_floor, "ledger_below_preserved_evidence")
    require(outstanding == 0, "unsettled_model_cost")
    require(cumulative < MAXIMUM_USD and cumulative + admission <= MAXIMUM_USD,
            "shared_cumulative_budget_exhausted")
    if previous is not None:
        require(cumulative >= amount(previous["cumulative_usd"])
                and snapshot["entry_count"] >= previous["entry_count"], "cumulative_ledger_decreased")


async def audit_ledger(db) -> dict:
    """One repeatable read of all days, entries and buckets; never settles cost."""
    from sqlalchemy import text

    await db.rollback()
    async with db.begin():
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        database = await db.scalar(text("SELECT current_database()"))
        daily = [dict(row) for row in (await db.execute(text("""SELECT budget_date,
            COALESCE(sum(actual_cost),0) AS actual,
            COALESCE(sum(CASE WHEN status='reserved' THEN reserved_cost ELSE 0 END),0) AS reserved,
            count(*) AS entries,
            count(*) FILTER (WHERE currency <> 'USD' OR currency IS NULL) AS non_usd,
            count(*) FILTER (WHERE actual_cost IS NULL OR reserved_cost IS NULL) AS missing_cost
            FROM model_cost_entries GROUP BY budget_date ORDER BY budget_date"""))).mappings()]
        buckets = [dict(row) for row in (await db.execute(text("""SELECT budget_date, spent_cost,
            reserved_cost FROM model_cost_buckets ORDER BY budget_date"""))).mappings()]
    days = {row["budget_date"]: row for row in daily}
    bucket_days = {row["budget_date"]: row for row in buckets}
    failures = []
    for day in days.keys() | bucket_days.keys():
        row = days.get(day, {"actual": Decimal(0), "reserved": Decimal(0)})
        bucket = bucket_days.get(day, {"spent_cost": Decimal(0), "reserved_cost": Decimal(0)})
        if row["actual"] != bucket["spent_cost"] or row["reserved"] != bucket["reserved_cost"]:
            failures.append({"code": "daily_ledger_bucket_mismatch", "budget_date": str(day)})
    if any(row["non_usd"] or row["missing_cost"] for row in daily):
        failures.append({"code": "missing_or_non_usd_cost"})
    actual = sum((row["actual"] for row in daily), Decimal(0))
    reserved = sum((row["reserved"] for row in daily), Decimal(0))
    return clone({"captured_at": now(), "database": database, "actual_usd": actual,
                  "outstanding_usd": reserved, "cumulative_usd": actual + reserved,
                  "remaining_usd": MAXIMUM_USD - actual - reserved,
                  "entry_count": sum(row["entries"] for row in daily), "daily_ledger": daily,
                  "daily_buckets": buckets, "guard_failures": failures,
                  "transaction": "repeatable_read; readonly", "cost_basis": "internal_conservative_ledger"})


def budget_day_window(*, utc_now: datetime | None = None, clock: float | None = None) -> tuple[str, float]:
    current = (utc_now or datetime.now(timezone.utc)).astimezone(SHANGHAI)
    midnight = (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    seconds = (midnight - current).total_seconds() - 5.0
    require(seconds > CASE_TIMEOUT_SECONDS, "budget_day_window_too_short")
    return current.date().isoformat(), (time.perf_counter() if clock is None else clock) + seconds


async def effective_runtime(db, private: dict[str, str]) -> tuple[dict, dict, dict]:
    from app.config import settings
    from app.observability.budget import resolve_runtime_pricing
    from app.services.eval_service import _judge_runtime, attach_judge_runtime
    from app.services.settings_service import get_effective_settings

    runtime = await get_effective_settings(db)
    runtime.update(embedding_dim=settings.embedding_dim, max_prompt_tokens=6000,
                   enable_agentic=False, enable_graphrag=False, graph_auto_build=False,
                   enable_llm_contextualizer=False, parser_profile="fast", rerank_provider="none",
                   provider_resilience_enabled=True)
    require(runtime.get("llm_provider") == "openai" and runtime.get("llm_model") == private["LLM_MODEL"]
            and safe_endpoint(runtime.get("llm_base_url")) == safe_endpoint(private["LLM_BASE_URL"]),
            "selected_candidate_runtime_mismatch")
    require(runtime.get("embedding_model") == private["EMBEDDING_MODEL"]
            and safe_endpoint(runtime.get("embedding_base_url")) == safe_endpoint(private["EMBEDDING_BASE_URL"]),
            "selected_embedding_runtime_mismatch")
    require(runtime.get("enable_verifier") is True and runtime.get("enable_regenerate") is True
            and runtime.get("max_generation_context_chunks") == 6, "ab_engine_runtime_policy_mismatch")
    require(not runtime.get("llm_fallback"), "unfrozen_candidate_fallback_route")
    price = resolve_runtime_pricing(runtime, runtime["llm_provider"], runtime["llm_model"], "eval_generation")
    require(price["billing_mode"] == "per_token", "same_model_judge_requires_per_token_pricing")
    for key in ("provider", "base_url", "api_key", "model"):
        setattr(settings, "eval_judge_" + key, runtime["llm_" + key])
    settings.eval_judge_input_cost_per_million = float(price["input_price"])
    settings.eval_judge_output_cost_per_million = float(price["output_price"])
    # This frozen A/B contract explicitly uses the candidate as Judge.
    settings.eval_judge_connection_id = ""
    runtime = await attach_judge_runtime(db, runtime)
    judge = _judge_runtime(runtime, strict=True)
    pricing = {}
    for name, config, capability, purpose in (("candidate", runtime, "llm", "eval_generation"),
                                             ("embedding", runtime, "embedding", "embedding"),
                                             ("judge", judge, "llm", "eval_metric")):
        quote = resolve_runtime_pricing(config, config[capability + "_provider"],
                                        config[capability + "_model"], purpose)
        require(sum(amount(quote[key]) for key in ("input_price", "output_price", "request_price")) > 0,
                "positive_real_provider_pricing_required")
        pricing[name] = {key: str(value) for key, value in quote.items()}
    await db.rollback()
    return runtime, judge, pricing


def runtime_identity(runtime: dict, judge: dict, pricing: dict) -> dict:
    from app.config import settings
    from app.evaluation.provenance import prompt_manifest, tool_schema_identity
    from app.rag.execution import DEFAULT_CALL_LIMIT
    from app.rag.prompt import answer_prompt_manifest

    return clone({
        "runtime": {key: runtime.get(key) for key in RUNTIME_KEYS},
        "judge": {key: judge.get(key) for key in ("llm_provider", "llm_model", "llm_base_url",
                   "llm_pricing_mode", "llm_input_cost_per_million", "llm_output_cost_per_million")},
        "pricing": pricing, "provider_policy": {key: getattr(settings, key) for key in SETTINGS_KEYS},
        "answer_profiles": {label: answer_prompt_manifest(profile) for label, profile in PROFILES.items()},
        "prompt_manifest": prompt_manifest(), "tool_schema": tool_schema_identity(),
        "engine_call_limit": DEFAULT_CALL_LIMIT,
        "historically_allowed_returned_model_identifiers": list(HISTORICAL_RETURNED_MODELS),
        "returned_model_identity_limit": "route_identifiers_do_not_prove_identical_model_weights",
    })


async def check_fixture_readonly(db, fixture: dict, runtime: dict) -> None:
    from sqlalchemy import select, text
    from app.models.chunk import Chunk
    from app.models.document import Document, DocumentVersion
    from app.models.knowledge_base import KnowledgeBase
    from scripts.resume_eval import validate_embedding_reuse

    require(await db.scalar(text("SELECT current_database()")) == DATABASE, "connected_database_identity_mismatch")
    require(await db.get(KnowledgeBase, uuid.UUID(fixture["knowledge_base_id"])) is not None,
            "fixture_knowledge_base_missing")
    chunks = list(await db.scalars(select(Chunk).where(
        Chunk.knowledge_base_id == uuid.UUID(fixture["knowledge_base_id"]))))
    validate_embedding_reuse(chunks, runtime)
    existing = {str(chunk.id): chunk for chunk in chunks}
    require(set(existing) == {chunk["id"] for chunk in fixture["chunks"]}, "fixture_chunk_set_changed")
    for chunk in fixture["chunks"]:
        saved = existing[chunk["id"]]
        embedding = [float(value) for value in saved.embedding] if saved.embedding is not None else []
        require(saved.content == chunk["content"] and saved.content_hash == chunk["content_hash"]
                and hashlib.sha256(json.dumps(embedding).encode()).hexdigest() == chunk["embedding_sha256"],
                "fixture_chunk_or_embedding_changed")
    for document in fixture["documents"].values():
        current = await db.get(Document, uuid.UUID(document["document_id"]))
        version = await db.get(DocumentVersion, uuid.UUID(document["version_id"]))
        require(current is not None and version is not None
                and str(current.current_version_id) == document["version_id"]
                and current.status == "indexed" and version.file_hash == document["sha256"],
                "fixture_document_version_changed")
    vector_type = await db.scalar(text("SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                                      "WHERE attrelid='chunks'::regclass AND attname='embedding' AND NOT attisdropped"))
    require(vector_type == f"vector({runtime['embedding_dim']})", "fixture_vector_dimension_changed")
    await db.rollback()


def base_messages(snapshot: dict, profile: str) -> list[dict]:
    from app.rag.prompt import system_prompt

    verify_snapshot(snapshot)
    generation = snapshot["generation"]
    return [{"role": "system", "content": system_prompt(profile)},
            *clone(generation["history"]), rendered_user_message(generation)]


def materialized_candidates(snapshot: dict):
    from app.retrieval.vector_search import Candidate

    candidates = []
    for row in clone(snapshot["generation"]["candidates"]):
        for key in ("chunk_id", "document_id", "document_version_id", "knowledge_base_id", "asset_id"):
            row[key] = uuid.UUID(row[key]) if row[key] else None
        candidates.append(Candidate(**row))
    return candidates


def assert_production_packing(snapshot: dict, profile: str) -> str:
    from app.rag.prompt import build_chat_messages_with_budget

    candidates = materialized_candidates(snapshot)
    generation = snapshot["generation"]
    messages, trace = build_chat_messages_with_budget(
        generation["question"], candidates, history=clone(generation["history"]), memories=[],
        max_prompt_tokens=6000, answer_profile=profile,
    )
    require(messages == base_messages(snapshot, profile), "replay_and_production_packed_messages_differ")
    packed = trace["_packed_candidates"]
    require(len(packed) == 6 and [str(candidate.chunk_id) for candidate in packed]
            == [candidate["chunk_id"] for candidate in generation["candidates"]]
            and [candidate.content for candidate in packed] == [candidate.content for candidate in candidates],
            "replay_and_production_packed_candidates_differ")
    return digest(messages)


def make_replay_engine(snapshot: dict, profile: str, *, dependencies=None):
    """Replace only evaluation planning/retrieval/context seams; use real engine stages."""
    from app.ingestion.tokenizer import estimate_tokens
    from app.rag.execution import RagContextState, RagExecutionEngine, RagPlanningState, RagRetrievalState

    frozen = clone(snapshot)
    verify_snapshot(frozen)

    class ReplayEngine(RagExecutionEngine):
        def __init__(self):
            super().__init__(dependencies=dependencies, answer_profile=profile)
            self.replay_contexts: list[dict] = []

        async def _stage_plan(self, request):
            require(request.question == frozen["generation"]["question"]
                    and request.history == frozen["generation"]["history"] and not request.memories,
                    "replay_original_question_history_or_memory_changed")
            return RagPlanningState(question=request.question, queries=[request.question],
                                    route=REPLAY_SCOPE, path=REPLAY_SCOPE)

        async def _stage_retrieve(self, request, planning):
            candidates = materialized_candidates(frozen)
            return RagRetrievalState(candidates=candidates, queries=[request.question], max_chunks=len(candidates),
                                     tool_call={"tool": "replay_evidence", "args": {"case_id": frozen["case_id"]},
                                                "result_count": len(candidates), "status": "replayed",
                                                "context_sha256": frozen["context_sha256"]})

        def _stage_context(self, request, candidates, *, queries=None, history_required=False):
            # Replay packs the frozen context verbatim; query representatives
            # and required history do not apply and are accepted only for
            # engine compatibility.
            require(digest([str(candidate.chunk_id) for candidate in candidates]) == frozen["candidate_order_sha256"],
                    "replay_candidate_order_changed")
            for actual, saved in zip(candidates, frozen["generation"]["candidates"], strict=True):
                require(all(getattr(actual, key) == saved[key] for key in
                            ("content", "heading_path", "page_from", "page_to")), "replay_candidate_content_changed")
            messages = base_messages(frozen, self.answer_profile)
            tokens = sum(estimate_tokens(row["content"]) + 4 for row in messages)
            require(tokens <= int(request.runtime_settings.get("max_prompt_tokens") or 6000),
                    "exact_replay_exceeds_prompt_budget")
            trace = {"scope": REPLAY_SCOPE, "context_sha256": frozen["context_sha256"],
                     "original_user_message_sha256": frozen["original_user_message_sha256"],
                     "messages_sha256": digest(messages), "actual_prompt_tokens": tokens,
                     "context_chunks": len(candidates), "historical_scores_available": False}
            self.replay_contexts.append(clone(trace))
            return RagContextState(messages=messages, candidates=candidates, trace=trace)

    return ReplayEngine()


class ProfileObservedEngine(ObservedEngine):
    def __init__(self, engine, history, *, pacer=None):
        super().__init__(engine, history)
        self.pacer = pacer

    async def stream(self, request):
        from app.rag.execution import RagCompleted

        completed = None
        async for event in super().stream(request):
            if isinstance(event, RagCompleted):
                completed = event
            else:
                yield event
        # Fully close the production stream/meter context before a guard can
        # raise. A verifier may have swallowed a provider error; do not allow
        # eval_service to launch its Judge in that state.
        if self.pacer is not None:
            self.pacer.raise_if_failed()
        if completed is not None:
            yield completed

    @property
    def answer_profile(self):
        return self.engine.answer_profile

    @property
    def answer_prompt_manifest(self):
        return self.engine.answer_prompt_manifest


def _safe_error(exc: BaseException) -> dict:
    code = getattr(exc, "code", None)
    if not code and isinstance(exc, StudyError):
        code = str(exc)
    return {"type": type(exc).__name__, "code": code if isinstance(code, str)
            and re.fullmatch(r"[A-Za-z0-9_]{1,100}", code) else type(exc).__name__}


def exception_chain(exc: BaseException) -> list[dict]:
    result, seen = [], set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        row = _safe_error(exc)
        response = getattr(exc, "response", None)
        if response is not None:
            row["http_status"] = response.status_code
        result.append(row)
        exc = exc.__cause__ or exc.__context__
    return result


def failure_result(trial: dict, code: str, *, kind: str = "infrastructure") -> dict:
    return {**trial, "status": "failed", "execution_status": "failed", "quality_status": "unscored_or_partial",
            "failure_kind": kind, "reason": code, "first_failure_reason": code,
            "errors": [{"code": code}], "metrics": {key: None for key in METRIC_KEYS},
            "metric_unscored_reasons": {key: code for key in METRIC_KEYS},
            "ledger_cost_delta_usd": None, "provider_invoice_cost_usd": None,
            "cost_unavailable_reason": "ledger_not_reconciled", "finished_at": now()}


def next_streak(current: int, result: dict) -> int:
    return current + 1 if result.get("execution_status") == "failed" else 0


class AttemptStore:
    """A started directory is a consumed trial, even after a process is killed."""

    def __init__(self, output: Path, inputs: dict, manifest_sha256: str):
        self.output = output
        self.matrix = clone(inputs["matrix"])
        require(self.matrix == execution_matrix(inputs["run_id"]), "execution_matrix_changed")
        self.manifest_sha256 = manifest_sha256
        self.case_metadata = clone(inputs.get("case_metadata", {}))
        self.root = output / "attempts"
        self.expected = {self.directory(trial).name: trial for trial in self.matrix}
        if self.root.exists():
            require(all(path.is_dir() and not path.is_symlink() and path.name in self.expected
                        for path in self.root.iterdir()), "unknown_attempt_artifact")
        seen_gap = False
        for trial in self.matrix:
            if not self.directory(trial).exists():
                seen_gap = True
            else:
                require(not seen_gap, "attempts_are_not_a_matrix_prefix")

    def directory(self, trial: dict) -> Path:
        return self.output / "attempts" / f"{trial['ordinal']:04d}-{trial['case_id']}-{trial['label']}-r{trial['repeat']}"

    def begin(self, trial: dict, ledger: dict) -> dict:
        rows = self.rows()
        pending = [row for row in rows if row["status"] == "not_run"]
        require(bool(pending) and trial_key(pending[0]) == trial_key(trial), "trial_not_next_pending_or_limit_reached")
        require(not any(row["status"] == "attempting" for row in rows), "previous_attempt_unfinished")
        require(all((self.directory(row) / "ledger.json").exists() for row in rows
                    if row["status"] in {"completed", "failed"}), "previous_attempt_ledger_not_reconciled")
        require(self.stop_reason() is None, "study_already_stopped")
        if trial["ordinal"] > 8:
            require(self.gate() == "passed", "first_eight_gate_not_passed")
        directory = self.directory(trial)
        directory.mkdir(parents=True, exist_ok=False)
        start = {**trial, "request_id": request_identity(trial), "started_at": now(),
                 "manifest_sha256": self.manifest_sha256, "ledger_before": clone(ledger)}
        write_json(directory / "start.json", start, exclusive=True)
        return start

    def complete(self, trial: dict, result: dict) -> None:
        require(self.directory(trial).exists() and trial_key(result) == trial_key(trial),
                "result_without_matching_consumed_trial")
        require(result.get("status") in {"completed", "failed"}
                and result.get("execution_status") in {"completed", "failed"}, "nonterminal_trial_result")
        write_json(self.directory(trial) / "result.json", {**clone(result), "manifest_sha256": self.manifest_sha256},
                   exclusive=True)

    def rows(self) -> list[dict]:
        rows = []
        for trial in self.matrix:
            directory = self.directory(trial)
            if not directory.exists():
                rows.append({**trial, **self.case_metadata.get(trial["case_id"], {}),
                             "status": "not_run", "execution_status": "not_run", "quality_status": "unscored",
                             "metrics": {key: None for key in METRIC_KEYS}, "reason": "not_started",
                             "ledger_cost_delta_usd": None, "provider_invoice_cost_usd": None})
                continue
            require((directory / "start.json").is_file(), "consumed_trial_start_checkpoint_missing")
            start = read_json(directory / "start.json")
            require(trial_key(start) == trial_key(trial) and start.get("manifest_sha256") == self.manifest_sha256
                    and start.get("request_id") == request_identity(trial), "attempt_start_identity_changed")
            if (directory / "result.json").exists():
                row = read_json(directory / "result.json")
                require(trial_key(row) == trial_key(trial) and row.get("manifest_sha256") == self.manifest_sha256,
                        "attempt_result_identity_changed")
                require(row.get("status") in {"completed", "failed"}, "attempt_result_nonterminal")
                if (directory / "ledger.json").exists():
                    observed_ledger = read_json(directory / "ledger.json")
                    require(trial_key(observed_ledger) == trial_key(trial)
                            and observed_ledger.get("manifest_sha256") == self.manifest_sha256,
                            "attempt_ledger_identity_changed")
                    row = merge_trial_observation(row, observed_ledger)
            else:
                row = {**trial, "status": "attempting", "execution_status": "failed",
                       "quality_status": "unscored_or_partial", "metrics": {key: None for key in METRIC_KEYS},
                       "reason": "started_without_terminal_result", "ledger_cost_delta_usd": None}
            row["started_at"] = start["started_at"]
            for key, value in self.case_metadata.get(trial["case_id"], {}).items():
                row.setdefault(key, value)
            row["request_id"] = start["request_id"]
            row["source_attempt"] = str(directory.relative_to(self.output))
            rows.append(row)
        return rows

    def recover_abandoned(self) -> int:
        recovered = 0
        for row in self.rows():
            if row["status"] == "attempting":
                result = failure_result(row, "interrupted_previous_process", kind="cancelled")
                path = self.directory(row) / "http.json"
                if path.exists():
                    saved = read_json(path)
                    result["llm_http_attempts"] = saved.get("records", [])
                    apply_identity_failure(result, result["llm_http_attempts"])
                    if saved.get("fatal_cost_error"):
                        apply_cost_uncertainty(result, saved["fatal_cost_error"])
                self.complete(row, result)
                recovered += 1
        return recovered

    def streak(self) -> int:
        streak = 0
        for row in self.rows():
            if row["status"] == "not_run":
                break
            if row["status"] != "attempting":
                streak = next_streak(streak, row)
        return streak

    def stop_reason(self) -> str | None:
        for row in self.rows():
            path = self.directory(row)
            if (path / "ledger-error.json").exists():
                return "ledger_anomaly_requires_review"
            if row.get("failure_kind") == "safety":
                return row.get("reason") or "safety_failure"
        if self.streak() >= 3:
            return "consecutive_execution_or_scoring_failure_limit"
        gate = self.gate()
        return "first_eight_infrastructure_gate_failed" if gate == "failed" else None

    def gate(self) -> str:
        rows = self.rows()[:8]
        if any(row["status"] in {"not_run", "attempting"} for row in rows):
            return "pending"
        if any(row.get("execution_status") != "completed" for row in rows):
            return "failed"
        if any(not (self.directory(row) / "ledger.json").exists() for row in rows):
            return "pending_ledger"
        return "passed"

    def known_floor(self, initial: Decimal) -> Decimal:
        floor = initial
        for row in self.rows():
            path = self.directory(row) / "start.json"
            if path.exists():
                floor = max(floor, amount(read_json(path)["ledger_before"]["cumulative_usd"]))
            if row.get("ledger_observed_total_usd") is not None:
                floor = max(floor, amount(row["ledger_observed_total_usd"]))
        return floor

    def save_report(self, *, ledger: dict | None = None, stop_reason: str | None = None) -> dict:
        rows = self.rows()
        completed = [row for row in rows if row["status"] in {"completed", "failed"}]
        failures = [row for row in completed if row.get("execution_status") == "failed"]
        http = [record for row in rows for record in row.get("llm_http_attempts", [])]
        report = {"schema_version": SCHEMA_VERSION, "run_id": self.matrix[0]["run_id"],
                  "manifest_sha256": self.manifest_sha256, "updated_at": now(), "planned": MAXIMUM_TRIALS,
                  "policy": POLICY, "results": rows, "summary": summary(rows, MAXIMUM_TRIALS),
                  "profiles": {label: summary([row for row in rows if row["label"] == label], 32)
                               for label in PROFILES}, "final_consecutive_failures": self.streak(),
                  "first_eight_gate": self.gate(), "stop_reason": stop_reason or self.stop_reason(),
                  "first_execution_failure": clone(failures[0]) if failures else None,
                  "latest_ledger": ledger, "cost_basis": "original_cumulative_internal_ledger",
                  "provider_invoice_cost_usd": None,
                  "returned_model_identifiers": dict(Counter(record["returned_model"] for record in http
                                                        if record.get("returned_model") is not None)),
                  "returned_model_unobserved": sum(record.get("returned_model") is None for record in http),
                  "returned_model_unobserved_reasons": dict(Counter(
                      record.get("returned_model_unavailable_reason", "metadata_not_observed")
                      for record in http if record.get("returned_model") is None)),
                  "quality_gate": "same_model_judge_not_independent; all_64_denominators_retained",
                  "timing_scope": "replayed_evidence_generation_verifier_judge_and_intentional_pacing; not_live_retrieval_or_SLO"}
        write_json(self.output / "report.json", report)
        return report


async def freeze_study(output: Path, private: dict[str, str]) -> dict:
    from app.db import SessionLocal, engine
    from app.ingestion.tokenizer import estimate_tokens

    require(not (output / "freeze.json").exists() and not (output / "attempts").exists(), "study_already_frozen_or_started")
    inputs = read_json(output / "inputs.json")
    verify_inputs(inputs)
    engine.echo = False
    try:
        async with SessionLocal() as db:
            runtime, judge, pricing = await effective_runtime(db, private)
            fixture = read_json(ROOT / inputs["source_paths"]["fixture"])
            await check_fixture_readonly(db, fixture, runtime)
            ledger = await audit_ledger(db)
            ledger_guard(ledger, known_floor=amount(inputs["known_ledger_floor_usd"]),
                         admission=CASE_ADMISSION_USD * MAXIMUM_TRIALS)
            messages = {}
            for snapshot in inputs["snapshots"]:
                messages[snapshot["case_id"]] = {}
                for label, profile in PROFILES.items():
                    assembled = base_messages(snapshot, profile)
                    require(sum(estimate_tokens(row["content"]) + 4 for row in assembled) <= 6000,
                            "exact_replay_exceeds_prompt_budget")
                    messages[snapshot["case_id"]][label] = digest(assembled)
                    require(assert_production_packing(snapshot, profile) == digest(assembled),
                            "production_packer_hash_changed")
            manifest = {"schema_version": SCHEMA_VERSION, "run_id": inputs["run_id"], "frozen_at": now(),
                        "inputs_sha256": file_digest(output / "inputs.json"), "policy": POLICY,
                        "matrix_sha256": digest(inputs["matrix"]), "files": source_hashes(inputs),
                        "metrics_policy_version": METRICS_POLICY_VERSION,
                        "runtime_identity": runtime_identity(runtime, judge, pricing),
                        "base_messages_sha256": messages, "ledger_at_freeze": ledger,
                        "adoption_policy": read_json(DEFAULT_OUTPUT / "adoption-policy.json"),
                        "adoption_policy_sha256": file_digest(DEFAULT_OUTPUT / "adoption-policy.json"),
                        "adoption_policy_id": read_json(DEFAULT_OUTPUT / "adoption-policy.json").get("policy_id"),
                        "model_calls_during_freeze": 0,
                        "old_outputs_policy": "read_only_immutable_historical_evidence"}
            write_json(output / "freeze.json", manifest, exclusive=True)
            return manifest
    finally:
        await engine.dispose()


async def evaluate_trial(db, *, trial: dict, snapshot: dict, case: dict, fixture: dict, dataset,
                         runtime: dict, pacer, budget_day_deadline: float,
                         secrets: tuple[str, ...], manifest: dict) -> dict:
    from sqlalchemy import select
    from app.evaluation.scoring_deadline import use_scoring_deadline
    from app.evaluation.verifier_diagnostics import capture_verifier_diagnostics
    from app.models.eval import EvalQuestion
    from app.observability.context import bind_context, reset_context
    from app.services.eval_service import EvalMetricIncompleteError, EvalScoringError, run_eval

    started = time.perf_counter()
    case_deadline = started + CASE_TIMEOUT_SECONDS
    token = bind_context(request_id=request_identity(trial), run_id=trial["run_id"],
                         case_id=trial["case_id"], profile=trial["profile"])
    engine = ProfileObservedEngine(make_replay_engine(snapshot, trial["profile"]),
                                   snapshot["generation"]["history"], pacer=pacer)
    ids, mapping = resolve_case_anchors(case, fixture["chunks"])
    evidence_groups = [anchor["matching_chunk_ids"] for anchor in mapping]
    suite = "resume-ab:" + ":".join(map(str, trial_key(trial)))
    result = {**trial, "category": case["category"], "split": "dev", "group": "hybrid",
              "retrieval_scope": REPLAY_SCOPE, "expected_refusal": case["expected_outcome"] == "refusal",
              "anchor_mapping": mapping, "expected_chunk_ids": ids, "expected_evidence_groups": evidence_groups,
              "status": "failed", "metrics": {key: None for key in METRIC_KEYS},
              "ledger_cost_delta_usd": None, "provider_invoice_cost_usd": None,
              "request_id": request_identity(trial), "errors": [],
              "replay_context_sha256": snapshot["context_sha256"],
              "snapshot_sha256": snapshot["generation_sha256"],
              "historical_row_sha256": snapshot["historical_row_sha256"],
              "historical_source_report": snapshot["historical_source_report"],
              "historical_source_report_sha256": snapshot.get("historical_source_report_sha256"),
              "historical_primary_row_sha256": snapshot.get("historical_primary_row_sha256"),
              "historical_retrieval_scores": None,
              "historical_retrieval_scores_reason": "not_retained; internal_candidate_numbers_are_synthetic_placeholders",
              "original_user_message_sha256": snapshot["original_user_message_sha256"],
              "initial_messages_sha256": digest(base_messages(snapshot, trial["profile"])),
              "answer_prompt_manifest": engine.answer_prompt_manifest}
    verifier_records: list[dict] = []
    scoring_diagnostics: dict = {}
    interrupted = False
    try:
        require(result["initial_messages_sha256"] == manifest["base_messages_sha256"][trial["case_id"]][trial["label"]],
                "frozen_generation_messages_changed")
        async with asyncio.timeout(min(case_deadline, budget_day_deadline) - time.perf_counter()):
            question = await db.scalar(select(EvalQuestion).where(EvalQuestion.suite_name == suite))
            require(question is None, "started_trial_already_has_eval_question")
            db.add(EvalQuestion(knowledge_base_id=uuid.UUID(fixture["knowledge_base_id"]),
                               suite_name=suite, case_id=case["case_id"],
                               dataset_version=dataset.manifest["dataset_version"], question=case["question"],
                               expected_answer=case["expected_answer"],
                               question_type="refusal" if case["expected_outcome"] == "refusal" else "business",
                               evidence_anchors=[anchor["quote"] for anchor in case["evidence_anchors"]],
                               expected_chunk_ids=ids))
            await db.commit()
            with capture_verifier_diagnostics(verifier_records, secrets=secrets), use_scoring_deadline(
                case_deadline=case_deadline, budget_day_deadline=budget_day_deadline, pacer=pacer,
                request_id=request_identity(trial), diagnostics=scoring_diagnostics,
            ):
                run = await run_eval(
                    db, uuid.UUID(fixture["knowledge_base_id"]), suite_name=suite,
                    dataset_version=dataset.manifest["dataset_version"], run_generation=True,
                    strict_judge=True, runtime_settings_override=runtime, rag_engine=engine,
                    allow_same_model_judge=True, baseline_selection="none",
                    dataset_identity_override={"dataset_hash": dataset.manifest["dataset_sha256"]},
                    expected_evidence_groups={case["case_id"]: evidence_groups},
                )
            require(len(run.detail["questions"]) == 1, "unexpected_eval_question_count")
            apply_scoring_evidence(result, run.metrics, run.detail["questions"][0])
            result.update(status="completed", eval_run_id=str(run.id))
    except BaseException as exc:
        interrupted = not isinstance(exc, Exception)
        result["errors"] = exception_chain(exc)
        result["reason"] = result["errors"][0]["code"]
        result["first_failure_reason"] = result["reason"]
        result["failure_phase"] = "engine" if engine.completed is None else "judge_or_persistence"
        if isinstance(exc, (EvalMetricIncompleteError, EvalScoringError)) and len(exc.details) == 1:
            apply_scoring_evidence(result, exc.metrics, exc.details[0])
            result["failure_kind"] = "quality" if isinstance(exc, EvalMetricIncompleteError) and exc.quality_only else "evaluation"
            if isinstance(exc, EvalMetricIncompleteError):
                result["strict_missing_metrics"] = exc.incomplete
        else:
            cause, seen = exc, set()
            while cause is not None and id(cause) not in seen:
                seen.add(id(cause))
                details = getattr(cause, "eval_partial_details", None)
                metrics = getattr(cause, "eval_partial_metrics", None)
                if isinstance(details, list) and len(details) == 1 and isinstance(metrics, dict):
                    apply_scoring_evidence(result, metrics, details[0])
                    break
                cause = cause.__cause__ or cause.__context__
        if interrupted:
            result["failure_kind"] = "cancelled"
        if any(row["code"] in {*SAFETY_FAILURE_REASONS, ProviderIdentityError.code, ProviderCostUncertaintyError.code}
               for row in result["errors"]):
            result["failure_kind"] = "safety"
        if isinstance(exc, StudyError):
            result["failure_kind"] = "safety"
        try:
            await db.rollback()
        except BaseException as rollback_error:
            result["errors"].extend(exception_chain(rollback_error))
    finally:
        if engine.completed is not None:
            from app.rag.generator import align_citations

            completed = engine.completed
            result.update(generated_answer=completed.answer,
                          retrieved_chunk_ids=[str(candidate.chunk_id) for candidate in completed.candidates],
                          cited_chunk_ids=[str(candidate.chunk_id) for candidate in align_citations(completed.answer, completed.verification.citations)],
                          verification_status=completed.verification.status,
                          verification_reason=completed.verification.reason,
                          rag_route=completed.route, rag_path=completed.execution.get("path"),
                          rag_corrections=completed.execution.get("corrections", 0),
                          engine_execution=clone(completed.execution))
        result["generation_trace"] = {
            "drafts": [draft for draft in engine.drafts if draft], "verifications": engine.verifications,
            "tool_calls": engine.completed.tool_calls if engine.completed else [],
            "messages": engine.completed.messages if engine.completed else None,
            "replay_contexts": engine.engine.replay_contexts,
        }
        result.update(verifier_diagnostics=verifier_records, scoring_budget=scoring_diagnostics,
                      first_token_latency_ms=engine.first_token_ms, engine_latency_ms=engine.engine_ms,
                      judge_latency_ms=sum(row.latency_ms for row in engine.judge_meter.records) if engine.judge_meter else None,
                      case_latency_ms=(time.perf_counter() - started) * 1000,
                      engine_calls=meter_report(engine.engine_meter), judge_calls=meter_report(engine.judge_meter),
                      engine_context_limit=engine.context_limit, engine_context_count=engine.context_count,
                      finished_at=now())
        result["provider_failure_history"] = provider_failure_history(result["engine_calls"], result["judge_calls"])
        annotate_case_result(result)
        for metric in METRIC_KEYS:
            result["metrics"].setdefault(metric, None)
        if result.get("execution_status") == "failed" and not result["errors"]:
            result["errors"].append({"code": result.get("reason") or result.get("verification_reason") or "execution_failed"})
        if result["errors"]:
            result.setdefault("first_failure_reason", result["errors"][0]["code"])
        reset_context(token)
    if interrupted:
        raise CaseInterrupted(result)
    return result


async def trial_ledger_entries(db, trial: dict) -> list[dict]:
    from sqlalchemy import text

    rows = (await db.execute(text("""SELECT id, budget_date, request_id, provider_call_id, purpose,
        provider, model, input_bytes, max_output_tokens, reserved_cost, actual_cost, token_in, token_out,
        status, currency, billing_mode, cost_basis, charge_reason, request_fingerprint,
        input_unit_price, output_unit_price, request_unit_price
        FROM model_cost_entries WHERE request_id=:request_id ORDER BY created_at, id"""),
        {"request_id": request_identity(trial)})).mappings()
    result = clone([dict(row) for row in rows])
    await db.rollback()
    return result


async def active_http_reservation(db, trial: dict) -> dict:
    from sqlalchemy import text

    rows = list((await db.execute(text("""SELECT id, provider_call_id, request_id, provider, model,
        purpose, reserved_cost, actual_cost, status, max_output_tokens, request_fingerprint
        FROM model_cost_entries WHERE request_id=:request_id AND status='reserved' ORDER BY created_at"""),
        {"request_id": request_identity(trial)})).mappings())
    await db.rollback()
    if len(rows) != 1 or rows[0]["provider_call_id"] is None:
        raise ProviderCostUncertaintyError("http_dispatch_has_no_unique_active_reservation")
    row = clone(dict(rows[0]))
    require(row["provider"] == "openai" and row["model"] == "deepseek-v4-flash-0731",
            "http_reservation_provider_identity_changed")
    return row


async def reconcile_trial_ledger(db, store: AttemptStore, trial: dict, ledger: dict, floor: Decimal) -> None:
    directory = store.directory(trial)
    if (directory / "ledger.json").exists():
        return
    start = read_json(directory / "start.json")
    try:
        ledger_guard(ledger, known_floor=floor, previous=start["ledger_before"])
        entries = await trial_ledger_entries(db, trial)
        require(all(row["status"] != "reserved" and row["currency"] == "USD" for row in entries),
                "trial_ledger_unsettled_or_currency_mismatch")
        require(all(row["provider"] == "openai" and row["model"] == "deepseek-v4-flash-0731"
                    for row in entries), "trial_provider_ledger_identity_mismatch")
        delta = amount(ledger["cumulative_usd"]) - amount(start["ledger_before"]["cumulative_usd"])
        require(sum(amount(row["actual_cost"]) for row in entries) == delta,
                "trial_cost_not_fully_attributed_to_request_identity")
        require(ledger["entry_count"] - start["ledger_before"]["entry_count"] == len(entries),
                "unattributed_new_ledger_entries")
        result = read_json(directory / "result.json")
        records = result.get("llm_http_attempts", [])
        coverage = http_cost_coverage(records, entries)
        uncertainty = result.get("cost_uncertainty_reason") or (
            coverage["failures"][0]["code"] if coverage["failures"] else None)
        saved = {**{key: trial[key] for key in ("run_id", "case_id", "profile", "repeat")},
                   "manifest_sha256": store.manifest_sha256,
                   "ledger_cost_delta_usd": None if uncertainty else str(delta),
                   "complete_cost_usd": None if uncertainty else str(delta),
                   "known_ledger_cost_delta_usd": str(delta), "http_cost_coverage": coverage,
                   "ledger_observed_total_usd": ledger["cumulative_usd"], "ledger_entries": entries,
                   "ledger_after": ledger, "provider_invoice_cost_usd": None,
                   "cost_basis": "internal_conservative_ledger_not_provider_invoice",
                   "cost_finalization": "uncertain" if uncertainty else "reconciled",
                   "cost_unavailable_reason": uncertainty}
        for key in ("first_failure_reason", "prior_result_reason", "errors", "provider_failure_history"):
            if key in result:
                saved[key] = clone(result[key])
        if uncertainty:
            apply_cost_uncertainty(saved, uncertainty)
        write_json(directory / "ledger.json", saved, exclusive=True)
        if uncertainty:
            raise ProviderCostUncertaintyError(uncertainty)
    except Exception as exc:
        path = directory / "ledger-error.json"
        if not path.exists():
            write_json(path, {"recorded_at": now(), "error": _safe_error(exc)}, exclusive=True)
        raise


async def execute_resume(output: Path, private: dict[str, str], *, phase: str) -> dict:
    from app.config import settings
    from app.db import SessionLocal, engine as db_engine
    from app.providers.openai_compatible import use_llm_http_hooks

    manifest, inputs, manifest_hash = verify_freeze(output)
    store = AttemptStore(output, inputs, manifest_hash)
    fixture = read_json(ROOT / inputs["source_paths"]["fixture"])
    dataset = load_resume_dataset(ROOT / inputs["source_paths"]["dataset"])
    cases = {case["case_id"]: case for case in dataset.select("dev")}
    snapshots = {snapshot["case_id"]: snapshot for snapshot in inputs["snapshots"]}
    initial_floor = max(amount(inputs["known_ledger_floor_usd"]), amount(manifest["ledger_at_freeze"]["cumulative_usd"]))
    ledger = None
    db_engine.echo = False
    try:
        async with SessionLocal() as db:
            runtime, judge, pricing = await effective_runtime(db, private)
            require(runtime_identity(runtime, judge, pricing) == manifest["runtime_identity"], "frozen_runtime_identity_changed")
            await check_fixture_readonly(db, fixture, runtime)
            ledger = await audit_ledger(db)
            ledger_guard(ledger, known_floor=store.known_floor(initial_floor))
            store.recover_abandoned()
            for row in store.rows():
                if row["status"] in {"completed", "failed"} and not (store.directory(row) / "ledger.json").exists():
                    await reconcile_trial_ledger(db, store, row, ledger, store.known_floor(initial_floor))
            if store.stop_reason():
                return store.save_report(ledger=ledger)
            if phase == "remaining":
                require(store.gate() == "passed", "first_eight_gate_not_passed")
            routes = {runtime["llm_base_url"].rstrip("/") + "/chat/completions": {runtime["llm_model"]}}
            secrets = tuple(value for config in (runtime, judge) for key, value in config.items()
                            if isinstance(value, str) and (key.endswith("api_key") or key.endswith("secret")) and value)
            pacer = make_identity_pacer(routes, secrets=secrets, checkpoint=lambda: checkpoint_http())
            pacing_path = output / "pacing.json"
            if pacing_path.exists():
                pacing = read_json(pacing_path)
                require(pacing.get("manifest_sha256") == manifest_hash, "pacing_state_identity_mismatch")
                require(not pacing.get("fatal_identity_error") and not pacing.get("fatal_cost_error"),
                        "persisted_provider_guard_failure_requires_review")
                next_request_at = float(pacing["next_request_not_before_epoch"])
                require(math.isfinite(next_request_at), "invalid_pacing_checkpoint")
                pacer.next_at = pacer.clock() + max(0.0, next_request_at - time.time())
            active: dict | None = None
            first_request = 0

            def checkpoint_http():
                if active is None:
                    return
                write_json(store.directory(active) / "http.json", {"records": clone(pacer.records[first_request:]),
                           "recorded_at": now(), "request_id": request_identity(active),
                           "fatal_identity_error": pacer.fatal_identity_error, "fatal_cost_error": pacer.fatal_cost_error})
                write_json(pacing_path, {"manifest_sha256": manifest_hash,
                           "next_request_not_before_epoch": time.time() + max(0.0, pacer.next_at - pacer.clock()),
                           "fatal_identity_error": pacer.fatal_identity_error, "fatal_cost_error": pacer.fatal_cost_error,
                           "recorded_at": now()})

            async def before_request(request):
                from app.observability.context import current_context

                require(request.method == "POST" and str(request.url) in routes,
                        "unexpected_llm_http_endpoint")
                require(active is not None and current_context().get("request_id") == request_identity(active),
                        "llm_http_request_identity_missing_or_changed")
                pacer.raise_if_failed()
                try:
                    async with SessionLocal() as ledger_db:
                        reservation = await active_http_reservation(ledger_db, active)
                    guard_retry_reservation(pacer.records[first_request:], reservation)
                except ProviderCostUncertaintyError as exc:
                    pacer.fatal_cost_error = exc.reason
                    checkpoint_http()
                    raise
                await pacer.before_request(request)
                pacer.records[-1].update(ledger_provider_call_id=reservation["provider_call_id"],
                                         ledger_entry_id=reservation["id"],
                                         ledger_reserved_cost_usd=reservation["reserved_cost"],
                                         ledger_request_fingerprint=reservation["request_fingerprint"],
                                         ledger_purpose=reservation["purpose"],
                                         ledger_effective_output_cap=reservation["max_output_tokens"])
                checkpoint_http()

            async def after_response(response):
                await pacer.after_response(response)
                index = response.request.extensions.get("resume_eval_request_index")
                if index is not None:
                    record = pacer.records[index]
                    if response.status_code == 429:
                        try:
                            body = response.json()
                        except ValueError:
                            body = None
                        if isinstance(body, dict):
                            record["error_response_has_completion"] = bool(body.get("choices"))
                            usage = body.get("usage")
                            if usage is not None:
                                record["error_response_usage_invalid"] = not isinstance(usage, dict) or any(
                                    type(value) is not int or value < 0 for value in usage.values())
                                if isinstance(usage, dict):
                                    record["usage"] = {key: value for key, value in usage.items()
                                                       if type(value) is int and value >= 0}
                    validate_returned_model(record)
                checkpoint_http()

            with use_llm_http_hooks({"request": [before_request], "response": [after_response]}):
                for trial in inputs["matrix"]:
                    row = store.rows()[trial["ordinal"] - 1]
                    if row["status"] != "not_run":
                        continue
                    if phase == "gate" and trial["ordinal"] > 8:
                        break
                    if trial["ordinal"] > 8:
                        require(store.gate() == "passed", "first_eight_gate_not_passed")
                    if store.stop_reason():
                        break
                    verify_freeze(output)
                    fresh_runtime, fresh_judge, fresh_pricing = await effective_runtime(db, private)
                    require(runtime_identity(fresh_runtime, fresh_judge, fresh_pricing) == manifest["runtime_identity"],
                            "frozen_runtime_identity_changed")
                    floor = store.known_floor(initial_floor)
                    latest = await audit_ledger(db)
                    ledger_guard(latest, known_floor=floor, admission=CASE_ADMISSION_USD, previous=ledger)
                    ledger = latest
                    budget_date, day_deadline = budget_day_window()
                    today = next((amount(day["actual"]) + amount(day["reserved"])
                                  for day in ledger["daily_ledger"] if day["budget_date"] == budget_date), Decimal(0))
                    runtime = dict(fresh_runtime)
                    runtime["max_daily_model_cost"] = daily_limit_for_cumulative_budget(
                        float(MAXIMUM_USD), float(amount(ledger["cumulative_usd"])), float(today),
                        current_limit=settings.max_daily_model_cost)
                    store.begin(trial, ledger)
                    active, first_request = trial, len(pacer.records)
                    wait_before = pacer.wait_ms
                    interrupted = False
                    try:
                        result = await evaluate_trial(db, trial=trial, snapshot=snapshots[trial["case_id"]],
                            case=cases[trial["case_id"]], fixture=fixture, dataset=dataset,
                            runtime=runtime, pacer=pacer, budget_day_deadline=day_deadline,
                            secrets=secrets, manifest=manifest)
                    except CaseInterrupted as exc:
                        result, interrupted = exc.result, True
                    except BaseException as exc:
                        result = failure_result(trial, _safe_error(exc)["code"],
                                                kind="cancelled" if not isinstance(exc, Exception) else "infrastructure")
                        result["errors"] = exception_chain(exc)
                        interrupted = not isinstance(exc, Exception)
                    result.update(llm_http_attempts=clone(pacer.records[first_request:]),
                                  llm_pacing_wait_ms=pacer.wait_ms - wait_before)
                    apply_identity_failure(result, result["llm_http_attempts"])
                    if pacer.fatal_cost_error:
                        apply_cost_uncertainty(result, pacer.fatal_cost_error)
                    for record in result["llm_http_attempts"]:
                        if record.get("returned_model") is None:
                            record["returned_model_unavailable_reason"] = (
                                "no_http_response" if record.get("http_status") is None else
                                "http_error_response" if record["http_status"] >= 400 else
                                "successful_response_did_not_expose_model_metadata")
                    checkpoint_http()
                    store.complete(trial, result)
                    active = None
                    store.save_report(ledger=None)
                    ledger = await audit_ledger(db)
                    await reconcile_trial_ledger(db, store, trial, ledger, floor)
                    report = store.save_report(ledger=ledger,
                                              stop_reason="execution_cancelled" if interrupted else None)
                    print(json.dumps({"trial": trial["ordinal"], "planned": MAXIMUM_TRIALS,
                                      "case_id": trial["case_id"], "profile": trial["profile"],
                                      "repeat": trial["repeat"], "execution_status": result["execution_status"],
                                      "quality_status": result["quality_status"],
                                      "consecutive_failures": store.streak()}, ensure_ascii=False), flush=True)
                    if interrupted or store.stop_reason():
                        return report
            return store.save_report(ledger=ledger)
    except BaseException as exc:
        store.save_report(ledger=ledger, stop_reason=_safe_error(exc)["code"])
        raise
    finally:
        await db_engine.dispose()


def inspect_study(output: Path) -> dict:
    if not (output / "inputs.json").exists():
        return {"status": "not_prepared", "case_ids": list(CASE_IDS), "planned": MAXIMUM_TRIALS, "policy": POLICY}
    inputs = read_json(output / "inputs.json")
    verify_inputs(inputs)
    result = {"status": "prepared", "run_id": inputs["run_id"], "planned": MAXIMUM_TRIALS,
              "inputs_sha256": file_digest(output / "inputs.json"), "policy": POLICY,
              "snapshot_count": len(inputs["snapshots"]), "model_calls_by_inspection": 0}
    if (output / "freeze.json").exists():
        manifest, inputs, manifest_hash = verify_freeze(output)
        store = AttemptStore(output, inputs, manifest_hash)
        rows = store.rows()
        result.update(status="frozen", manifest_sha256=manifest_hash)
        result.update(attempted=sum(row["status"] != "not_run" for row in rows),
                      not_run=sum(row["status"] == "not_run" for row in rows),
                      active=sum(row["status"] == "attempting" for row in rows),
                      final_consecutive_failures=store.streak(), first_eight_gate=store.gate(),
                      stop_reason=store.stop_reason(), frozen_source_files=len(manifest["files"]))
    return result


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "freeze", "inspect", "execute-resume"))
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--run-id", default="optimization-v3-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    parser.add_argument("--historical-summary", type=Path, default=DEFAULT_HISTORY)
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--private-env", type=Path, default=PRIVATE_ENV)
    parser.add_argument("--phase", choices=("gate", "remaining", "all"), default="gate")
    parser.add_argument("--allow-paid", action="store_true")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        output = output_path(args.output_dir)
        if args.command == "prepare":
            inputs = prepare_inputs(output=output, run_id=args.run_id,
                                    history_path=args.historical_summary.resolve(), fixture_path=args.fixture.resolve())
            result = {"status": "prepared", "run_id": inputs["run_id"], "planned": MAXIMUM_TRIALS,
                      "output": str(output / "inputs.json"), "model_calls": 0}
        elif args.command == "inspect":
            result = inspect_study(output)
        else:
            require(args.command != "execute-resume" or args.allow_paid, "explicit_allow_paid_required")
            private = load_private_environment(args.private_env.resolve())
            output.mkdir(parents=True, exist_ok=True)
            with paid_study_lock(), isolated_environment(private, output):
                if args.command == "freeze":
                    manifest = asyncio.run(freeze_study(output, private))
                    result = {"status": "frozen", "run_id": manifest["run_id"], "model_calls": 0,
                              "source_files": len(manifest["files"]), "output": str(output / "freeze.json")}
                else:
                    report = asyncio.run(execute_resume(output, private, phase=args.phase))
                    result = {"run_id": report["run_id"], "summary": report["summary"],
                              "first_eight_gate": report["first_eight_gate"], "stop_reason": report["stop_reason"],
                              "output": str(output / "report.json")}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result.get("stop_reason") else 0
    except BaseException as exc:
        print("resume_ab_evaluation_failed:" + _safe_error(exc)["code"], file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
