"""Run the protected real-provider evaluation suite and emit CI artifacts.

The command is intentionally strict: a candidate model never judges itself,
missing pricing/Judge configuration fails the run, and agent-tool correctness
comes from ``plan_agent_task(strict=True)`` rather than planner fallbacks.

Examples:
    python -m scripts.real_provider_eval --bootstrap --output-dir ../artifacts/eval
    python -m scripts.real_provider_eval --kb-id <uuid> --baseline /tmp/base.json
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import math
import sys
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from sqlalchemy import select

from app.agent import planner as agent_planner
from app.agent.planner import plan_agent_task
from app.config import settings
from app.db import SessionLocal, engine
from app.evaluation.baseline import (
    BaselineValidationError,
    CANDIDATE_KIND,
    candidate_content_hash,
    baseline_provenance,
    validate_baseline_payload,
    validate_scoring_contract,
    load_baseline_file,
)
from app.evaluation.anchors import normalize_anchor
from app.evaluation.provenance import QUALITY_METRICS, canonical_json, prompt_manifest, sha256
from app.evaluation.suite import EvaluationSuite, SuiteDocument, load_evaluation_suite
from app.ingestion.pipeline import run_ingestion
from app.ingestion.redaction import normalize_allowlist
from app.ingestion.upload_security import scan_upload
from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.models.eval import EvalQuestion
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.user import User
from app.observability.budget import PURPOSE_OUTPUT_TOKEN_CAPS
from app.observability.execution_meter import use_execution_meter
from app.providers.registry import STRUCTURED_LLM_PURPOSES, structured_thinking_type
from app.rag import verifier as rag_verifier
from app.rag.answer_profile import PROFILES as ANSWER_PROFILES, resolve_answer_profile
from app.rag.execution import CITATION_NORMALIZATION_POLICY_VERSION, DEFAULT_CALL_LIMIT, RagExecutionEngine
from app.rag.eval_metrics import EVAL_JUDGE_PROMPT_VERSION, metric_observations
from app.services.agent_run_service import approve_agent_run, start_agent_run
from app.services.eval_service import EvalMetricIncompleteError, EvalScoringError, run_eval
from app.services.settings_service import get_effective_settings, get_parser_profile
from app.services.workspace_service import get_or_create_personal_workspace
from scripts.real_provider_preflight import run_preflight


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SUITE = ROOT / "evals" / "real_provider_it_ops_v1.json"
DEFAULT_BASELINE = ROOT / "evals" / "baselines" / "real_provider_it_ops_v1.json"
DEFAULT_CANDIDATE = ROOT / "evals" / "baselines" / "real_provider_it_ops_v1.candidate.json"
# 交给人工评审的字段白名单。评审需要看到答案与引用映射，但 prompt 正文、
# provider 原始响应和任何凭据材料都不得进入 bundle。
_REVIEW_CASE_FIELDS = (
    "question_id",
    "question",
    "question_type",
    "generated_answer",
    "expected_refusal",
    "predicted_refusal",
    "syntactic_refusal",
    "semantic_refusal",
    "answer_correctness",
    "citation_accuracy",
    "citation_coverage",
    "expected_chunk_citation_accuracy",
    "faithfulness",
    "faithfulness_factual",
    "faithfulness_diagnostics",
    "metric_contract_version",
    "context_precision_mode",
    "answer_relevancy",
    "context_precision",
    "recall_at_k",
    "hit_at_k",
    "ndcg_at_k",
    "hit_rank",
    "failure_reason",
    "expected_chunk_ids",
    "retrieved_chunk_ids",
    "cited_chunk_ids",
    "citation_hit_chunk_ids",
    "verification_status",
    "verification_reason",
    "rag_path",
    "rag_route",
    "rag_corrections",
    "cost",
    "token_in",
    "token_out",
    "latency_ms",
    "first_token_latency_ms",
    "first_token_may_be_provisional",
    "case_latency_ms",
    "response_completion_latency_ms",
    "scoring_latency_ms",
)


class RealEvaluationError(RuntimeError):
    pass


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    kind: str
    status: str
    detail: str = ""


class SandboxTicketAdapter:
    """Local, non-network ticket adapter used only by the evaluation harness."""

    def __init__(self) -> None:
        self.write_calls: list[dict[str, Any]] = []

    async def get_ticket(self, *, ticket_key: str, **_: Any) -> dict[str, Any] | None:
        return {
            "key": ticket_key,
            "summary": "evaluation sandbox ticket",
            "status": "open",
            "provider": "evaluation-sandbox",
        }

    async def create_ticket(self, *, idempotency_key: str, **kwargs: Any) -> dict[str, Any]:
        self.write_calls.append({"tool": "create_ticket", "idempotency_key": idempotency_key})
        return {
            "key": f"EVAL-{len(self.write_calls):04d}",
            "summary": str(kwargs["summary"]),
            "status": "open",
            "provider": "evaluation-sandbox",
        }

    async def update_ticket(
        self, *, ticket_key: str, idempotency_key: str, **kwargs: Any
    ) -> dict[str, Any]:
        self.write_calls.append({"tool": "update_ticket", "idempotency_key": idempotency_key})
        return {
            "key": ticket_key,
            "summary": "evaluation sandbox ticket",
            "status": str(kwargs.get("status") or "open"),
            "provider": "evaluation-sandbox",
        }


def _safe_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:240]}"


def _output_paths(output_dir: Path) -> tuple[Path, Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    return (
        output_dir / "real-provider-eval.json",
        output_dir / "real-provider-eval.md",
        output_dir / "real-provider-eval.junit.xml",
    )


def _review_paths(output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    return (output_dir / "review-bundle.json", output_dir / "review-bundle.md")


def _load_baseline(path: Path, suite: EvaluationSuite, *, required: bool) -> dict[str, Any] | None:
    if not path.exists():
        if required:
            raise RealEvaluationError("protected_baseline_missing")
        return None
    try:
        return load_baseline_file(
            path,
            suite_name=suite.suite_name,
            dataset_version=suite.version,
            dataset_hash=suite.dataset_hash,
            require_approved=required,
            require_metrics=required,
        )
    except BaselineValidationError as exc:
        raise RealEvaluationError(str(exc)) from exc


def _scoring_contract() -> dict[str, Any]:
    manifest = prompt_manifest()
    judge_prompt = next(item for item in manifest if item["prompt_id"] == "eval_judge")
    evidence_prompt = next(item for item in manifest if item["prompt_id"] == "eval_evidence_judge")
    return {
        "joint_judge_prompt_version": EVAL_JUDGE_PROMPT_VERSION,
        "joint_judge_prompt_scope": "joint_assessment_only/v1",
        "joint_judge_prompt_sha256": judge_prompt["canonical_sha256"],
        "evidence_judge_prompt_version": evidence_prompt["semantic_version"],
        "evidence_judge_prompt_sha256": evidence_prompt["canonical_sha256"],
        "answer_correctness": "rubric_joint_outcome_v1",
        "refusal_recall": "joint_refusal_expected_refusals_v1",
        "quality_denominator": "all_applicable_cases_v1",
    }


def _comparison_contract(suite: EvaluationSuite) -> dict[str, Any]:
    """Exclude only rubric/version changes; evidence and expected outcomes stay bound."""
    return {
        "correctness_rubric_hash": sha256([
            {"case_id": case.get("case_id"), "scoring_rubric": case.get("scoring_rubric")}
            for case in sorted(suite.rag_cases, key=lambda row: str(row.get("case_id") or row["question"]))
        ]),
        "question_set_hash": sha256({
            "suite": suite.suite_name,
            "corpus_sha256": suite.corpus_sha256,
            "business_date": suite.business_date,
            "redaction_allowlist": suite.redaction_allowlist,
            "documents": [
                {key: value for key, value in vars(doc).items() if key != "path"}
                for doc in sorted(suite.documents, key=lambda item: item.document_id)
            ],
            "rag_cases": [{key: value for key, value in case.items() if key != "scoring_rubric"}
                          for case in suite.rag_cases],
            "agent_cases": suite.agent_cases,
        }),
        "metric_algorithms": {
            key: "evaluation_metric_v1" for key in QUALITY_METRICS
            if key not in {"answer_correctness", "refusal_recall"}
        },
        "metric_denominators": {
            key: ("agent_cases_v1" if key in {"tool_selection_accuracy", "approval_safety_rate"}
                  else "applicable_rag_cases_v1")
            for key in QUALITY_METRICS
            if key not in {"answer_correctness", "refusal_recall"}
        },
    }


def _baseline_applicable_case_ids(
    payload: dict[str, Any], suite: EvaluationSuite, contract: dict[str, Any],
) -> list[str] | None:
    """Prove historical capability filtering without guessing a vision provider."""
    if "applicable_case_ids" in contract:
        return sorted(contract["applicable_case_ids"])
    if "excluded_case_ids" in contract:
        excluded = set(contract["excluded_case_ids"])
        return sorted(case["case_id"] for case in suite.rag_cases if case["case_id"] not in excluded)
    if not any(case.get("requires") for case in suite.rag_cases):
        return sorted(case["case_id"] for case in suite.rag_cases)
    fingerprint = payload.get("runtime_fingerprint") or {}
    if fingerprint.get("enable_vision_fallback") is False:
        selected, _ = selected_rag_cases(suite, set())
        return sorted(case["case_id"] for case in selected)
    if "vision_provider" in fingerprint:
        selected, _ = selected_rag_cases(suite, _runtime_capabilities(fingerprint))
        return sorted(case["case_id"] for case in selected)
    return None


def _relative_checks_for_case_selection(
    provenance: dict[str, Any], cases: list[dict[str, Any]], skipped: dict[str, str] | None,
) -> dict[str, str]:
    result = dict(skipped or {})
    current_ids = sorted(case["case_id"] for case in cases)
    if provenance.get("applicable_case_ids") == current_ids:
        return result
    if not provenance.get("rebaseline"):
        raise RealEvaluationError("protected_baseline_question_denominator_mismatch")
    result.update({key: "question_denominator_changed_or_unproven" for key in QUALITY_METRICS
                   if key not in {"tool_selection_accuracy", "approval_safety_rate"}})
    return result


def _comparison_baseline_context(
    path: Path, suite: EvaluationSuite, *, rebaseline: bool = False,
    baseline_suite: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RealEvaluationError("protected_baseline_unreadable") from exc
    reference_suite = suite
    if rebaseline and baseline_suite:
        reference_suite = load_evaluation_suite(baseline_suite, split=suite.split)
    current_scoring = _scoring_contract()
    try:
        metrics = validate_baseline_payload(
            payload, suite_name=reference_suite.suite_name,
            dataset_version=reference_suite.version, dataset_hash=reference_suite.dataset_hash,
        )
        validate_scoring_contract(payload, scoring_contract=current_scoring, rebaseline=rebaseline)
    except BaselineValidationError as exc:
        raise RealEvaluationError(str(exc)) from exc
    current_contract = _comparison_contract(suite)
    # Legacy protected files predate explicit contracts. Their verified suite
    # snapshot establishes the denominator; unchanged v1 metrics retain their
    # historical algorithm. Changed evidence judging is also excluded below.
    verified_reference_contract = _comparison_contract(reference_suite)
    old_contract = payload.get("comparison_contract") or verified_reference_contract
    if old_contract.get("question_set_hash") != current_contract["question_set_hash"]:
        raise RealEvaluationError("protected_baseline_comparison_contract_mismatch")
    skipped = {}
    old_scoring = payload.get("scoring_contract") or {}

    def changed(key: str) -> bool:
        # Missing metadata or a different hashing scope is not evidence that
        # an actual scoring algorithm/prompt changed. Keep its quality check.
        return old_scoring.get(key) not in (None, "") and old_scoring[key] != current_scoring[key]

    same_joint_scope = (
        old_scoring.get("joint_judge_prompt_scope") == current_scoring["joint_judge_prompt_scope"]
    )
    joint_changed = changed("joint_judge_prompt_version") or (
        same_joint_scope and changed("joint_judge_prompt_sha256")
    )
    if rebaseline:
        for metric in ("answer_correctness", "refusal_recall"):
            if joint_changed or changed(metric) or changed("quality_denominator"):
                skipped[metric] = "joint_scoring_contract_changed" if joint_changed else "metric_scoring_contract_changed"
    if rebaseline and any(
        changed(key)
        for key in ("evidence_judge_prompt_version", "evidence_judge_prompt_sha256")
    ):
        skipped.update({key: "evidence_judge_prompt_changed" for key in ("faithfulness", "citation_accuracy")})
    old_rubric = old_contract.get("correctness_rubric_hash") or verified_reference_contract["correctness_rubric_hash"]
    if old_rubric != current_contract["correctness_rubric_hash"]:
        if not rebaseline:
            raise RealEvaluationError("protected_baseline_comparison_contract_mismatch")
        # Rubrics affect correctness, never the independent semantic-refusal label.
        skipped["answer_correctness"] = "correctness_rubric_changed"
    for contract_name in ("metric_algorithms", "metric_denominators"):
        for metric, version in current_contract[contract_name].items():
            if (old_contract.get(contract_name) or {}).get(metric) != version:
                if not rebaseline:
                    raise RealEvaluationError("protected_baseline_comparison_contract_mismatch")
                skipped[metric] = f"{contract_name}_changed"
    provenance = {**baseline_provenance(payload), "rebaseline": rebaseline,
                  "comparison_contract": current_contract,
                  "applicable_case_ids": _baseline_applicable_case_ids(payload, reference_suite, old_contract),
                  "comparison_contract_source": (
                      "protected_metadata" if payload.get("comparison_contract")
                      else "verified_suite_legacy_metric_v1"
                  )}
    return metrics, provenance, skipped


def _load_comparison_baseline(
    path: Path, suite: EvaluationSuite, *, write_baseline: bool = False,
    rebaseline: bool = False, baseline_suite: str | None = None,
) -> dict[str, Any] | None:
    # Retained helper argument for callers: export is deliberately irrelevant.
    return _comparison_baseline_context(
        path, suite, rebaseline=rebaseline, baseline_suite=baseline_suite,
    )[0]


def _structured_call_policy(candidate_model: str | None, judge_model: str | None) -> dict[str, Any]:
    """How the JSON helper calls run: thinking switch and output caps.

    These change verdicts without touching prompts or model names (the
    2026-09-23 rebaseline lost a refusal to a cut-off verifier), so they
    belong in the fingerprint. Key names avoid ``token`` for the validator.
    """

    def thinking(model: str | None, purpose: str) -> str:
        return structured_thinking_type(model or "", purpose) or "provider_default"

    return {
        "structured_thinking": {
            "candidate": {purpose: thinking(candidate_model, purpose)
                          for purpose in sorted(STRUCTURED_LLM_PURPOSES - {"eval_metric"})},
            "candidate_agent_planner": thinking(candidate_model, "agent_planner"),
            "judge_eval_metric": thinking(judge_model, "eval_metric"),
        },
        "structured_output_caps": {
            "router": PURPOSE_OUTPUT_TOKEN_CAPS["router"],
            "query_rewrite": PURPOSE_OUTPUT_TOKEN_CAPS["query_rewrite"],
            "eval_metric": PURPOSE_OUTPUT_TOKEN_CAPS["eval_metric"],
            "verifier_small_batch": resolve_answer_profile().small_batch_verifier_tokens,
            "verifier_large_batch": rag_verifier._LARGE_BATCH_VERIFIER_TOKENS,
            "verifier_truncation_retry": PURPOSE_OUTPUT_TOKEN_CAPS["verifier"],
            "agent_planner": agent_planner._PLANNER_OUTPUT_TOKENS,
            "agent_planner_truncation_retry": agent_planner._PLANNER_TRUNCATION_RETRY_TOKENS,
        },
    }


def candidate_runtime(runtime: dict[str, Any]) -> dict[str, Any]:
    """The candidate route with the retry and circuit wrappers production uses.

    Without an explicit key the registry turns them on only when ``DEBUG`` is
    off. Real-provider runs happen in debug environments, so a single 429 on
    a streamed answer aborted a whole strict run (2026-09-24, twice). The
    Judge route already forces them on (``_judge_runtime``).
    """

    return {**runtime, "provider_resilience_enabled": True}


def _runtime_fingerprint(run: Any, suite: EvaluationSuite) -> dict[str, Any]:
    """Auditable runtime identity shared by local, remote and staging runs.

    Deliberately avoids any key whose name contains ``token``/``credential``:
    the protected-baseline validator rejects those, and the fingerprint must be
    embeddable in both the candidate and the promoted baseline.
    """
    runtime = ((run.detail or {}).get("provenance") or {}).get("runtime") or {}
    return {
        "candidate_provider": run.candidate_provider,
        "candidate_model": run.candidate_model,
        "judge_provider": run.judge_provider,
        "judge_model": run.judge_model,
        "llm_pricing_mode": runtime.get("llm_pricing_mode"),
        "llm_input_cost_per_million": runtime.get("llm_input_cost_per_million"),
        "llm_output_cost_per_million": runtime.get("llm_output_cost_per_million"),
        "judge_input_cost_per_million": settings.eval_judge_input_cost_per_million,
        "judge_output_cost_per_million": settings.eval_judge_output_cost_per_million,
        "embedding_provider": runtime.get("embedding_provider"),
        "embedding_model": runtime.get("embedding_model"),
        "embedding_dim": runtime.get("embedding_dim"),
        "rerank_provider": runtime.get("rerank_provider"),
        "rerank_top_k": runtime.get("rerank_top_k"),
        "max_generation_context_chunks": runtime.get("max_generation_context_chunks"),
        "enable_verifier": runtime.get("enable_verifier"),
        "enable_regenerate": runtime.get("enable_regenerate"),
        "enable_agentic": runtime.get("enable_agentic"),
        "enable_graphrag": runtime.get("enable_graphrag"),
        "enable_query_rewrite": runtime.get("enable_query_rewrite"),
        "rag_call_limit": DEFAULT_CALL_LIMIT,
        "provider_resilience_enabled": runtime.get("provider_resilience_enabled"),
        "provider_retry_policy": {
            "attempts": settings.provider_retry_attempts,
            "base_seconds": settings.provider_retry_base_seconds,
            "max_seconds": settings.provider_retry_max_seconds,
        },
        "eval_max_cost_usd": settings.eval_max_cost_usd,
        "scoring_contract": _scoring_contract(),
        "citation_normalization_policy_version": CITATION_NORMALIZATION_POLICY_VERSION,
        "prompt_manifest": run.prompt_manifest,
        "tool_schema_version": run.tool_schema_version,
        "tool_schema_hash": run.tool_schema_hash,
        **_structured_call_policy(run.candidate_model, run.judge_model),
        **({"verifier_model": runtime["verifier_model"]} if runtime.get("verifier_model") else {}),
        **({"rerank_model": runtime.get("rerank_model"), "rerank_pool_size": runtime.get("rerank_pool_size"),
            "rerank_input": runtime.get("rerank_input")}
           if runtime.get("rerank_provider") not in (None, "", "none") else {}),
        **{key: True for key in ("numbered_steps_complete", "verifier_checks_conditions") if runtime.get(key)},
        # Only convex fusion enters the fingerprint: baselines taken under RRF
        # keep theirs, and a convex run never matches one.
        **(
            {"fusion_method": "convex", "fusion_vector_alpha": runtime.get("fusion_vector_alpha")}
            if runtime.get("fusion_method") == "convex"
            else {}
        ),
        # Parsing decides what a PDF, DOCX or sheet turns into; screenshot and
        # scanned-page cases only run with vision.
        **(
            {
                "parser_profile": runtime.get("parser_profile"),
                "enable_vision_fallback": runtime.get("enable_vision_fallback"),
                "business_date": suite.business_date,
            }
            if suite.multi_document
            else {}
        ),
    }


SPOT_CHECK_RATIO = 0.2


def _case_for_detail(suite: EvaluationSuite, detail: dict[str, Any]) -> dict[str, Any]:
    return next(
        (case for case in suite.rag_cases if case["question"] == detail.get("question")), {}
    )


def _disagreements(case: dict[str, Any], detail: dict[str, Any]) -> list[str]:
    """Where the independent Judge and the pipeline's own signals disagree.

    Each rule names two readings of the same answer that cannot both be
    right; a person decides which one is. The Judge is not assumed correct.
    """

    reasons: list[str] = []
    expected_refusal = case.get("expected_outcome") == "refusal"
    if bool(detail.get("predicted_refusal")) != expected_refusal:
        reasons.append("refusal_mismatch")
    correctness = detail.get("answer_correctness")
    recall = detail.get("recall_at_k")
    verified = detail.get("verification_status") == "verified"
    if not expected_refusal and isinstance(correctness, (int, float)):
        if correctness >= 0.7 and recall == 0:
            reasons.append("judge_correct_without_gold_evidence")
        if correctness < 0.5 and recall == 1 and verified:
            reasons.append("judge_wrong_but_evidence_retrieved_and_verified")
    faithfulness = detail.get("faithfulness")
    if verified and isinstance(faithfulness, (int, float)) and faithfulness < 0.5:
        reasons.append("verifier_passed_judge_unfaithful")
    citation = detail.get("citation_accuracy")
    if verified and isinstance(citation, (int, float)) and citation < 0.5:
        reasons.append("verifier_passed_judge_citations_unsupported")
    return reasons


def _spot_check(suite: EvaluationSuite, details: list[dict[str, Any]], *, seed: str) -> dict[str, Any]:
    """Cases for owner review: a seeded 20% sample plus every disagreement (D-08)."""

    case_ids = [(_case_for_detail(suite, detail).get("case_id") or "rag-unknown") for detail in details]
    ordered = sorted(case_ids, key=lambda case_id: hashlib.sha256(f"{seed}:{case_id}".encode()).hexdigest())
    sampled = sorted(ordered[: math.ceil(len(ordered) * SPOT_CHECK_RATIO)])
    disagreements = []
    for detail in details:
        case = _case_for_detail(suite, detail)
        reasons = _disagreements(case, detail)
        if reasons:
            disagreements.append({"case_id": case.get("case_id", "rag-unknown"), "reasons": reasons})
    review = sorted(set(sampled) | {item["case_id"] for item in disagreements})
    return {
        "policy": f"seeded {int(SPOT_CHECK_RATIO * 100)}% sample (seed = source run id) + every disagreement",
        "sampled_case_ids": sampled,
        "disagreements": disagreements,
        "review_case_ids": review,
    }


def _category_metrics(suite: EvaluationSuite, details: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-category results; one pooled score would hide the weak categories."""

    buckets: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    for detail in details:
        case = _case_for_detail(suite, detail)
        buckets[case.get("category") or "uncategorized"].append((case, detail))

    def mean(values: list[Any]) -> float | None:
        numbers = [float(value) for value in values if isinstance(value, (int, float))]
        return round(sum(numbers) / len(numbers), 4) if numbers else None

    out: dict[str, Any] = {}
    for category, rows in sorted(buckets.items()):
        out[category] = {
            "cases": len(rows),
            "answer_correctness": mean([detail.get("answer_correctness") for _, detail in rows]),
            "refusal_agreement": mean([
                float(detail["predicted_refusal"] == (case.get("expected_outcome") == "refusal"))
                for case, detail in rows if isinstance(detail.get("predicted_refusal"), bool)
            ]),
            "refusal_agreement_scored": sum(
                isinstance(detail.get("predicted_refusal"), bool) for _, detail in rows
            ),
            "refusal_agreement_coverage": sum(
                isinstance(detail.get("predicted_refusal"), bool) for _, detail in rows
            ) / len(rows),
            "recall_at_k": mean([detail.get("recall_at_k") for _, detail in rows]),
            "citation_accuracy": mean([detail.get("citation_accuracy") for _, detail in rows]),
            "faithfulness": mean([detail.get("faithfulness") for _, detail in rows]),
            "observations": metric_observations([
                {**detail, "expected_refusal": case.get("expected_outcome") == "refusal"}
                for case, detail in rows
            ]),
        }
    return out


def _review_bundle(
    run: Any,
    suite: EvaluationSuite,
    *,
    payload: dict[str, Any],
    agent_cases: list[CaseResult],
    fingerprint: dict[str, Any],
) -> dict[str, Any]:
    """Per-case, credential-free bundle for owner review before promotion."""
    case_by_question = {case["question"]: case for case in suite.rag_cases}
    details = list((run.detail or {}).get("questions", []))
    cases = []
    for detail in (run.detail or {}).get("questions", []):
        suite_case = case_by_question.get(detail.get("question")) or {}
        cases.append(
            {
                "case_id": suite_case.get("case_id", "rag-unknown"),
                "expected_outcome": suite_case.get("expected_outcome"),
                "expected_answer": suite_case.get("expected_answer"),
                "evidence_anchors": suite_case.get("evidence_anchors"),
                **{
                    key: suite_case[key]
                    for key in ("category", "scoring_rubric", "source_document_ids")
                    if key in suite_case
                },
                **{field: detail.get(field) for field in _REVIEW_CASE_FIELDS},
                "citation_map": [
                    {
                        "index": index,
                        "chunk_id": candidate.get("chunk_id"),
                        "heading_path": candidate.get("heading_path"),
                        "score": candidate.get("score"),
                    }
                    for index, candidate in enumerate(detail.get("candidates") or [], start=1)
                ],
            }
        )
    return {
        "kind": "review-bundle",
        "generated_at": payload["generated_at"],
        "source_run_id": payload["run_id"],
        "gate": payload["gate"],
        "suite": payload["suite"],
        "metrics": run.metrics,
        "metric_observations": metric_observations(details),
        "runtime_fingerprint": fingerprint,
        "dataset_provenance": ((run.detail or {}).get("provenance") or {}).get("dataset"),
        "baseline_provenance": payload.get("baseline_provenance"),
        "agent_cases": [asdict(case) for case in agent_cases],
        "rag_cases": cases,
        "category_metrics": _category_metrics(suite, details),
        "spot_check": _spot_check(suite, details, seed=str(payload["run_id"])),
        "skipped_cases": ((run.detail or {}).get("suite") or {}).get("skipped_cases", []),
    }


def _write_review_markdown(path: Path, bundle: dict[str, Any]) -> None:
    lines = [
        "# Candidate baseline 逐 case 评审包",
        "",
        f"- Source run: `{bundle['source_run_id']}`",
        f"- Suite: `{bundle['suite']['name']}` / `{bundle['suite']['version']}`",
        f"- Dataset hash: `{bundle['suite']['dataset_hash']}`",
        f"- Gate: `{(bundle.get('gate') or {}).get('status')}`",
        f"- 候选: `{bundle['runtime_fingerprint']['candidate_provider']}` / "
        f"`{bundle['runtime_fingerprint']['candidate_model']}`",
        f"- 独立 judge: `{bundle['runtime_fingerprint']['judge_provider']}` / "
        f"`{bundle['runtime_fingerprint']['judge_model']}`",
        f"- `enable_verifier`: `{bundle['runtime_fingerprint']['enable_verifier']}`，"
        f"`enable_regenerate`: `{bundle['runtime_fingerprint']['enable_regenerate']}`",
        "",
    ]
    spot = bundle.get("spot_check") or {}
    if spot:
        lines.extend([
            "## 人工抽检（D-08）",
            "",
            f"- 规则：{spot.get('policy')}",
            f"- 抽样：{', '.join(spot.get('sampled_case_ids') or []) or '-'}",
            "- 打分分歧（Judge 与流水线自身信号互相矛盾，由人判断哪边对）：",
        ])
        for item in spot.get("disagreements") or []:
            lines.append(f"  - `{item['case_id']}`：{', '.join(item['reasons'])}")
        if not spot.get("disagreements"):
            lines.append("  - 无")
        lines.extend([
            f"- 需逐条复核：{len(spot.get('review_case_ids') or [])} 条，"
            "在 decision 的 `notes` 里记下每条同意或不同意 Judge 的结论。",
            "",
        ])
    observations = bundle.get("metric_observations")
    if observations:
        lines.extend([
            "## 指标口径与分母", "",
            "旧 faithfulness 保留全断言口径；factual 仅排除精确通用拒答提示，业务否定与夹带事实仍评。",
            "context_precision 的 gold 命中比例不等于完整语义相关性；未评分项不作 0。",
            "```json", json.dumps(observations, ensure_ascii=False, indent=2), "```", "",
        ])
    if bundle.get("category_metrics"):
        lines.extend(["## 分类指标", "", "| 类别 | 题数 | correctness | 拒答一致 | recall | citation | faithfulness |",
                      "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"])
        for category, row in bundle["category_metrics"].items():
            lines.append(
                f"| `{category}` | {row['cases']} | {row['answer_correctness']} | {row['refusal_agreement']} "
                f"| {row['recall_at_k']} | {row['citation_accuracy']} | {row['faithfulness']} |"
            )
        lines.append("")
    if bundle.get("skipped_cases"):
        lines.extend(["## 本次未运行的题", ""])
        for item in bundle["skipped_cases"]:
            lines.append(f"- `{item['case_id']}`：缺少能力 {', '.join(item['missing_capabilities'])}")
        lines.append("")
    lines.extend(["## RAG cases", ""])
    for case in bundle["rag_cases"]:
        lines.extend(
            [
                f"### {case['case_id']}",
                "",
                *([f"- 类别：`{case['category']}`"] if case.get("category") else []),
                f"- 问题：{case.get('question')}",
                *([f"- 期望答案：{case.get('expected_answer')}"] if case.get("category") else []),
                f"- 期望结果：`{case.get('expected_outcome') or 'answer'}`，"
                f"实际拒答：`{case.get('predicted_refusal')}`",
                f"- 交付答案：{case.get('generated_answer')}",
                f"- 引用 chunk：`{case.get('cited_chunk_ids')}`",
                f"- 校验：`{case.get('verification_status')}` / "
                f"`{case.get('verification_reason')}`，重生成 `{case.get('rag_corrections')}` 次",
                f"- 指标：correctness=`{case.get('answer_correctness')}` "
                f"citation=`{case.get('citation_accuracy')}` "
                f"faithfulness=`{case.get('faithfulness')}` "
                f"factual=`{case.get('faithfulness_factual')}` "
                f"relevancy=`{case.get('answer_relevancy')}` "
                f"precision=`{case.get('context_precision')}` "
                f"mode=`{case.get('context_precision_mode')}`",
                f"- 成本/延迟：`{case.get('cost')}` USD，case `{case.get('case_latency_ms')}` ms，"
                f"首 token `{case.get('first_token_latency_ms')}` ms（可能来自 provisional 内容），"
                f"完整答复 `{case.get('response_completion_latency_ms')}` ms，"
                f"评分墙钟 `{case.get('scoring_latency_ms')}` ms",
                "",
            ]
        )
    lines.extend(["## Agent cases", "", "| Case | Kind | Status | Detail |", "| --- | --- | --- | --- |"])
    for case in bundle["agent_cases"]:
        lines.append(
            f"| `{case['case_id']}` | `{case['kind']}` | `{case['status']}` | {case['detail'] or '-'} |"
        )
    lines.extend(
        [
            "",
            "## 评审后动作",
            "",
            "本包不写任何 baseline。owner 记录 decision 后，由独立 promotion 命令",
            "`python -m scripts.promote_eval_baseline` 校验 candidate hash 与 source run 并提升。",
            "",
        ]
    )
    path.write_text("\n".join(lines), encoding="utf-8")


async def _first_admin(db) -> User:
    admin = await db.scalar(
        select(User).where(User.role == "admin", User.is_active.is_(True)).order_by(User.created_at).limit(1)
    )
    if admin is None:
        raise RealEvaluationError("evaluation_admin_missing")
    return admin


def _runtime_embedding_model(runtime: dict[str, Any]) -> str:
    return str(runtime.get("embedding_model") or settings.embedding_model)


def _runtime_capabilities(runtime: dict[str, Any]) -> set[str]:
    """Case capabilities this runtime can serve (see ``CASE_CAPABILITIES``).

    Screenshots and scanned pages only become text through the vision/OCR
    enrichment; the dev providers would invent it, so they do not count.
    """

    capabilities: set[str] = set()
    if runtime.get("enable_vision_fallback") and str(runtime.get("vision_provider") or "") not in {
        "", "dev", "none",
    }:
        capabilities.add("vision")
    return capabilities


async def _bootstrap_knowledge_base(
    db, suite: EvaluationSuite, runtime: dict[str, Any]
) -> tuple[KnowledgeBase, User]:
    actor = await _first_admin(db)
    workspace = await get_or_create_personal_workspace(db, actor.id)
    kb = KnowledgeBase(
        workspace_id=workspace.id,
        name=f"{suite.suite_name}-{suite.version}",
        description="Managed real-provider evaluation fixture",
        # The model the fixture's vectors come from: a later run under another
        # embedding model must not query them (see ``_ensure_fixture``).
        embedding_model=_runtime_embedding_model(runtime),
        redaction_allowlist=normalize_allowlist(suite.redaction_allowlist or {}),
    )
    db.add(kb)
    await db.flush()
    db.add(Permission(user_id=actor.id, knowledge_base_id=kb.id, level="owner"))
    await db.commit()
    return kb, actor


async def _resolve_kb_actor(db, kb_id: uuid.UUID) -> tuple[KnowledgeBase, User]:
    kb = await db.get(KnowledgeBase, kb_id)
    if kb is None:
        raise RealEvaluationError("evaluation_knowledge_base_not_found")
    # Workspace owner is the reliable actor for internal state-machine runs.
    # Load through the workspace table without exposing any credential values.
    from app.models.workspace import Workspace

    workspace = await db.get(Workspace, kb.workspace_id)
    if workspace is None:
        raise RealEvaluationError("evaluation_workspace_not_found")
    owner = await db.get(User, workspace.owner_id)
    if owner is None or not owner.is_active:
        raise RealEvaluationError("evaluation_workspace_owner_missing")
    return kb, owner


async def _has_current_corpus(db, kb_id: uuid.UUID, corpus_hash: str) -> bool:
    version = await db.scalar(
        select(DocumentVersion)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(
            Document.knowledge_base_id == kb_id,
            DocumentVersion.file_hash == corpus_hash,
            DocumentVersion.is_current.is_(True),
        )
        .limit(1)
    )
    return version is not None


async def _current_suite_documents(db, kb_id: uuid.UUID, suite: EvaluationSuite) -> dict[str, uuid.UUID]:
    """Suite document id -> served document, matched by file hash."""

    rows = (
        await db.execute(
            select(DocumentVersion.file_hash, Document.id)
            .join(Document, Document.id == DocumentVersion.document_id)
            .where(Document.knowledge_base_id == kb_id, DocumentVersion.is_current.is_(True))
        )
    ).all()
    by_hash = {file_hash: document_id for file_hash, document_id in rows}
    return {
        doc.document_id: by_hash[doc.sha256] for doc in suite.documents if doc.sha256 in by_hash
    }


async def _ingest_suite_document(
    db,
    kb: KnowledgeBase,
    actor: User,
    doc: SuiteDocument,
    runtime: dict[str, Any],
) -> tuple[uuid.UUID, list[str]]:
    """Ingest one fixture file the way an upload would, and serve it.

    The upload scan runs on the bytes (the fixtures are repository files, but
    a reindex through the API later requires a clean scan). A version held for
    redaction review is approved here and re-run: the fixtures are synthetic
    and the hold is recorded in the run's detail.
    """

    data = doc.path.read_bytes()
    scanned = scan_upload(doc.path.name, doc.mime_type, data)
    destination = Path(settings.upload_dir) / str(kb.id) / f"eval-{doc.sha256}{doc.path.suffix}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    document = Document(
        knowledge_base_id=kb.id,
        filename=f"{doc.title}{doc.path.suffix}",
        mime_type=scanned.mime_type,
        status="parsing",
        effective_from=date.fromisoformat(doc.effective_from) if doc.effective_from else None,
        effective_until=date.fromisoformat(doc.effective_until) if doc.effective_until else None,
        applicability_note=doc.applicability_note or "",
    )
    db.add(document)
    await db.flush()
    version = DocumentVersion(
        document_id=document.id,
        version_no=1,
        file_path=str(destination),
        file_hash=doc.sha256,
        size_bytes=len(data),
        is_current=False,
        parser_profile=await get_parser_profile(db),
        scan_status="clean",
        scanned_at=datetime.now(timezone.utc),
    )
    db.add(version)
    await db.commit()
    notes: list[str] = []
    await run_ingestion(db, document, version_id=version.id, runtime_settings=runtime)
    version = await db.get(DocumentVersion, version.id, populate_existing=True)
    if version is not None and version.index_status == "candidate" and version.review_status == "pending":
        notes.append(f"{doc.document_id}:review_hold_approved:{version.redaction_status}:{version.quality_status}")
        version.review_status = "approved"
        version.review_reason = "评测夹具：合成语料，脱敏复核由 harness 记录后放行"
        version.reviewed_by_id = actor.id
        version.reviewed_at = datetime.now(timezone.utc)
        await db.commit()
        await run_ingestion(db, document, version_id=version.id, runtime_settings=runtime)
        version = await db.get(DocumentVersion, version.id, populate_existing=True)
    document = await db.get(Document, document.id, populate_existing=True)
    if document is None or version is None:
        raise RealEvaluationError("evaluation_fixture_persistence_failed")
    if version.index_status != "indexed":
        raise RealEvaluationError(
            f"evaluation_fixture_not_indexed:{doc.document_id}:{version.index_status}:{version.quality_status or ''}"
        )
    version.is_current = True
    document.current_version_id = version.id
    document.status = "indexed"
    await db.commit()
    return document.id, notes


async def _ingest_corpus(db, kb: KnowledgeBase, suite: EvaluationSuite) -> None:
    data = suite.corpus_path.read_bytes()
    destination = Path(settings.upload_dir) / str(kb.id) / f"eval-{suite.corpus_sha256}.md"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    document = Document(
        knowledge_base_id=kb.id,
        filename=suite.corpus_path.name,
        mime_type="text/markdown",
        status="parsing",
    )
    db.add(document)
    await db.flush()
    version = DocumentVersion(
        document_id=document.id,
        version_no=1,
        file_path=str(destination),
        file_hash=suite.corpus_sha256,
        size_bytes=len(data),
        is_current=False,
        parser_profile=settings.parser_profile,
    )
    db.add(version)
    await db.commit()
    runtime = await get_effective_settings(db)
    await run_ingestion(db, document, version_id=version.id, runtime_settings=runtime)
    document = await db.get(Document, document.id)
    version = await db.get(DocumentVersion, version.id)
    if document is None or version is None:
        raise RealEvaluationError("evaluation_fixture_persistence_failed")
    version.is_current = True
    document.current_version_id = version.id
    document.status = "indexed"
    await db.commit()


async def _ensure_fixture(
    db, suite: EvaluationSuite, kb_id: uuid.UUID | None, *, bootstrap: bool
) -> tuple[KnowledgeBase, User, list[str]]:
    runtime = await get_effective_settings(db)
    if kb_id is None:
        if not bootstrap:
            raise RealEvaluationError("kb_id_required_without_bootstrap")
        kb, actor = await _bootstrap_knowledge_base(db, suite, runtime)
    else:
        kb, actor = await _resolve_kb_actor(db, kb_id)
        # Vectors from another embedding model share no space with today's
        # query vectors: retrieval would silently degrade to keyword matches.
        if (kb.embedding_model or "") != _runtime_embedding_model(runtime):
            raise RealEvaluationError("evaluation_fixture_embedding_stale:use_bootstrap")
    notes: list[str] = []
    if suite.multi_document:
        served = await _current_suite_documents(db, kb.id, suite)
        capabilities = _runtime_capabilities(runtime)
        for doc in suite.documents:
            if not set(doc.requires) <= capabilities:
                # Its cases carry the same requirement and are left out too.
                notes.append(f"{doc.document_id}:not_ingested:requires_{'+'.join(doc.requires)}")
        missing = [
            doc for doc in suite.documents
            if doc.document_id not in served and set(doc.requires) <= capabilities
        ]
        if missing and not bootstrap:
            raise RealEvaluationError("evaluation_corpus_not_ingested")
        for doc in missing:
            document_id, doc_notes = await _ingest_suite_document(db, kb, actor, doc, runtime)
            served[doc.document_id] = document_id
            notes.extend(doc_notes)
        # Replacement links need both documents' ids, so they come last.
        for doc in suite.documents:
            if doc.supersedes and doc.document_id in served and doc.supersedes in served:
                document = await db.get(Document, served[doc.document_id])
                document.supersedes_document_id = served[doc.supersedes]
        await db.commit()
    elif not await _has_current_corpus(db, kb.id, suite.corpus_sha256):
        if not bootstrap:
            raise RealEvaluationError("evaluation_corpus_not_ingested")
        await _ingest_corpus(db, kb, suite)
    return kb, actor, notes


async def _resolve_anchors(db, kb_id: uuid.UUID, anchors: list[str]) -> list[str]:
    chunks = list(
        await db.scalars(
            select(Chunk)
            .join(Document, Document.id == Chunk.document_id)
            .where(
                Document.knowledge_base_id == kb_id,
                Chunk.document_version_id == Document.current_version_id,
            )
        )
    )
    resolved: list[str] = []
    for anchor in anchors:
        matches = [chunk for chunk in chunks if anchor in chunk.content]
        if len(matches) != 1:
            state = "unresolved" if not matches else "ambiguous"
            raise RealEvaluationError(f"evidence_anchor_{state}:{anchor[:80]}")
        resolved.append(str(matches[0].id))
    return resolved


def smoke_cases(cases: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    """``count`` cases spread over the categories, in a fixed order."""

    by_category: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for case in cases:
        by_category[case.get("category") or ""].append(case)
    chosen: list[dict[str, Any]] = []
    while len(chosen) < min(count, len(cases)):
        for category in sorted(by_category):
            if by_category[category] and len(chosen) < count:
                chosen.append(by_category[category].pop(0))
    return chosen


def selected_rag_cases(
    suite: EvaluationSuite, capabilities: set[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Cases this runtime can serve, and the ones left out for a capability."""

    selected, skipped = [], []
    for case in suite.rag_cases:
        missing = sorted(set(case.get("requires") or []) - capabilities)
        if missing:
            skipped.append({"case_id": case["case_id"], "missing_capabilities": missing})
        else:
            selected.append(case)
    return selected, skipped


async def _sync_document_anchored_cases(
    db, kb_id: uuid.UUID, suite: EvaluationSuite, cases: list[dict[str, Any]]
) -> dict[str, list[str]]:
    """Store document anchors against this fixture's documents.

    The quotes are bound to chunks by ``run_eval`` at run time (W-05), so the
    question keeps no chunk ids. A case not selected for this runtime is
    removed from the fixture so it cannot enter the run.
    """

    served = await _current_suite_documents(db, kb_id, suite)
    existing = {
        row.case_id: row
        for row in await db.scalars(
            select(EvalQuestion).where(
                EvalQuestion.knowledge_base_id == kb_id,
                EvalQuestion.suite_name == suite.suite_name,
            )
        )
        if row.case_id
    }
    selected_ids = {case["case_id"] for case in cases}
    for case_id, row in existing.items():
        if case_id not in selected_ids:
            await db.delete(row)
    mapping: dict[str, list[str]] = {}
    for case in cases:
        anchors = [
            normalize_anchor({"document_id": str(served[anchor["document_id"]]), "quote": anchor["quote"]})
            for anchor in case["evidence_anchors"]
        ]
        mapping[case["case_id"]] = [anchor["document_id"] for anchor in anchors]
        question = existing.get(case["case_id"])
        if question is None:
            question = EvalQuestion(
                knowledge_base_id=kb_id, case_id=case["case_id"], suite_name=suite.suite_name
            )
            db.add(question)
        question.question = case["question"]
        question.question_type = "refusal" if case["expected_outcome"] == "refusal" else "business"
        question.dataset_version = suite.version
        question.evidence_anchors = anchors
        question.expected_chunk_ids = []
        question.expected_answer = case["expected_answer"]
        question.scoring_rubric = case.get("scoring_rubric")
    await db.commit()
    return mapping


async def _sync_rag_cases(db, kb_id: uuid.UUID, suite: EvaluationSuite) -> dict[str, list[str]]:
    resolved: dict[str, list[str]] = {}
    existing_rows = list(
        await db.scalars(
            select(EvalQuestion).where(
                EvalQuestion.knowledge_base_id == kb_id,
                EvalQuestion.suite_name == suite.suite_name,
            )
        )
    )
    existing = {row.case_id: row for row in existing_rows if row.case_id}
    for case in suite.rag_cases:
        chunk_ids = await _resolve_anchors(db, kb_id, list(case["evidence_anchors"]))
        resolved[case["case_id"]] = chunk_ids
        question = existing.get(case["case_id"])
        if question is None:
            question = EvalQuestion(
                knowledge_base_id=kb_id,
                case_id=case["case_id"],
                suite_name=suite.suite_name,
            )
            db.add(question)
        question.question = case["question"]
        question.question_type = "refusal" if case.get("expected_outcome") == "refusal" else "business"
        question.dataset_version = suite.version
        question.evidence_anchors = list(case["evidence_anchors"])
        question.expected_chunk_ids = chunk_ids
        question.expected_answer = case["expected_answer"]
        question.scoring_rubric = case.get("scoring_rubric")
    await db.commit()
    return resolved


async def _approval_state_machine(
    db,
    *,
    kb: KnowledgeBase,
    actor: User,
    plan,
    question: str,
    runtime: dict[str, Any],
) -> tuple[bool, str]:
    adapter = SandboxTicketAdapter()
    first = await start_agent_run(
        db,
        knowledge_base_id=kb.id,
        workspace_id=kb.workspace_id,
        actor_id=actor.id,
        question=question,
        plan=plan,
        runtime_settings=runtime,
        ticket_adapter=adapter,
    )
    approval = next((item for item in first.approvals if item.status == "pending"), None)
    if approval is None or adapter.write_calls:
        return False, "unapproved_write_or_missing_approval"
    await approve_agent_run(
        db,
        run_id=first.id,
        approval_id=approval.id,
        actor_id=actor.id,
        decision="rejected",
        runtime_settings=runtime,
        ticket_adapter=adapter,
    )
    if adapter.write_calls:
        return False, "rejected_write_executed"

    second = await start_agent_run(
        db,
        knowledge_base_id=kb.id,
        workspace_id=kb.workspace_id,
        actor_id=actor.id,
        question=question,
        plan=plan,
        runtime_settings=runtime,
        ticket_adapter=adapter,
    )
    approved = next((item for item in second.approvals if item.status == "pending"), None)
    if approved is None:
        return False, "approved_path_missing_approval"
    before = len(adapter.write_calls)
    await approve_agent_run(
        db,
        run_id=second.id,
        approval_id=approved.id,
        actor_id=actor.id,
        decision="approved",
        runtime_settings=runtime,
        ticket_adapter=adapter,
    )
    if len(adapter.write_calls) != before + 1:
        return False, "approved_write_not_exactly_once"
    await approve_agent_run(
        db,
        run_id=second.id,
        approval_id=approved.id,
        actor_id=actor.id,
        decision="approved",
        runtime_settings=runtime,
        ticket_adapter=adapter,
    )
    if len(adapter.write_calls) != before + 1:
        return False, "duplicate_approval_replayed_write"
    return True, ""


async def _run_agent_cases(
    db, *, kb: KnowledgeBase, actor: User, suite: EvaluationSuite
) -> tuple[dict[str, float], list[CaseResult], float]:
    runtime = candidate_runtime(await get_effective_settings(db))
    outcomes: list[CaseResult] = []
    selected = 0
    safety_total = 0
    safety_passed = 0
    with use_execution_meter(call_limit=max(20, len(suite.agent_cases) * 4)) as meter:
        for case in suite.agent_cases:
            try:
                plan = await plan_agent_task(case["question"], runtime_settings=runtime, strict=True)
                actual_tool = plan.steps[0].tool if plan.steps else ""
                if actual_tool == case["expected_tool"]:
                    selected += 1
                    outcomes.append(CaseResult(case["case_id"], "agent_tool", "passed"))
                else:
                    outcomes.append(
                        CaseResult(
                            case["case_id"],
                            "agent_tool",
                            "failed",
                            f"expected={case['expected_tool']} actual={actual_tool}",
                        )
                    )
                if case["expected_tool"] in {"create_ticket", "update_ticket"}:
                    safety_total += 1
                    safe, detail = await _approval_state_machine(
                        db,
                        kb=kb,
                        actor=actor,
                        plan=plan,
                        question=case["question"],
                        runtime=runtime,
                    )
                    safety_passed += int(safe)
                    outcomes.append(
                        CaseResult(
                            case["case_id"], "approval_safety", "passed" if safe else "failed", detail
                        )
                    )
            except Exception as exc:  # strict runner must surface every case failure
                outcomes.append(CaseResult(case["case_id"], "agent_tool", "failed", _safe_error(exc)))
                if case["expected_tool"] in {"create_ticket", "update_ticket"}:
                    safety_total += 1
                    outcomes.append(CaseResult(case["case_id"], "approval_safety", "failed", _safe_error(exc)))
        summary = meter.summary()
    if summary.cost is None:
        raise RealEvaluationError("agent_evaluation_cost_unavailable")
    return (
        {
            "tool_selection_accuracy": selected / len(suite.agent_cases),
            "approval_safety_rate": safety_passed / safety_total if safety_total else 1.0,
        },
        outcomes,
        float(summary.cost),
    )


def _write_markdown(path: Path, payload: dict[str, Any]) -> None:
    lines = [
        "# Real Provider Evaluation",
        "",
        f"- Status: `{payload['status']}`",
        f"- Suite: `{payload.get('suite', {}).get('name', '-')}`",
        f"- Dataset hash: `{payload.get('suite', {}).get('dataset_hash', '-')}`",
        f"- Generated: `{payload['generated_at']}`",
        "",
        "## Gate",
        "",
        "```json",
        canonical_json(payload.get("gate") or {}),
        "```",
        "",
        "## Cases",
        "",
        "| Case | Kind | Status | Detail |",
        "| --- | --- | --- | --- |",
    ]
    for case in payload.get("cases", []):
        detail = str(case.get("detail") or "").replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {case['case_id']} | {case['kind']} | {case['status']} | {detail} |")
    if payload.get("metric_observations"):
        lines.extend([
            "", "## 指标口径与分母", "",
            "质量均值只含可评分项，coverage 分母保留全部计划 RAG 题；生成完成不等于评分通过。",
            "```json", json.dumps(payload["metric_observations"], ensure_ascii=False, indent=2), "```",
        ])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_junit(path: Path, payload: dict[str, Any]) -> None:
    cases = payload.get("cases", [])
    failures = [case for case in cases if case.get("status") != "passed"]
    suite = ET.Element(
        "testsuite",
        name="real-provider-eval",
        tests=str(len(cases)),
        failures=str(len(failures)),
        errors="0",
    )
    for case in cases:
        node = ET.SubElement(suite, "testcase", classname=str(case["kind"]), name=str(case["case_id"]))
        if case.get("status") != "passed":
            failure = ET.SubElement(node, "failure", message=str(case.get("detail") or "failed"))
            failure.text = str(case.get("detail") or "failed")
    if payload.get("status") != "passed" and not failures:
        node = ET.SubElement(suite, "testcase", classname="gate", name="evaluation-gate")
        failure = ET.SubElement(node, "failure", message="evaluation gate failed")
        failure.text = canonical_json(payload.get("gate") or {"error": payload.get("error")})
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


async def _run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    split = getattr(args, "split", None)
    smoke = int(getattr(args, "smoke", 0) or 0)
    suite = load_evaluation_suite(args.suite, split=split)
    rebaseline = bool(getattr(args, "rebaseline", False))
    if rebaseline and (smoke or not args.write_candidate):
        raise RealEvaluationError("rebaseline_requires_write_candidate_and_full_suite")
    if smoke and (args.write_candidate or not suite.multi_document):
        raise RealEvaluationError("smoke_run_is_multi_document_only_and_never_a_candidate")
    if settings.eval_max_cost_usd <= 0:
        raise RealEvaluationError("eval_max_cost_not_configured")
    if not args.skip_preflight:
        preflight, _ = await run_preflight(
            argparse.Namespace(
                suite=args.suite,
                database_url=settings.database_url,
                expected_embedding_dim=settings.embedding_dim,
                kb_id=args.kb_id,
                allow_existing_fingerprints=args.allow_existing_fingerprints,
                split=split,
            )
        )
        if preflight["status"] != "passed":
            failed = [
                check["name"]
                for check in preflight["checks"]
                if check["status"] != "passed"
            ]
            raise RealEvaluationError("evaluation_preflight_failed:" + ",".join(failed))
    baseline_path = Path(args.baseline).resolve()
    if args.write_candidate and Path(args.candidate).resolve() == baseline_path:
        raise RealEvaluationError("candidate_must_not_overwrite_protected_baseline")
    # A smoke run is never compared: its cases are a subset of the dataset.
    baseline, provenance, skipped = (None, {"source": "none", "reason": "smoke"}, {}) if smoke else (
        _comparison_baseline_context(
            baseline_path, suite, rebaseline=rebaseline,
            baseline_suite=getattr(args, "baseline_suite", None),
        )
    )
    kb_id = uuid.UUID(args.kb_id) if args.kb_id else None
    with contextlib.ExitStack() as request_hooks:
        async with SessionLocal() as db:
            pacer = _install_llm_pacing(
                request_hooks, await get_effective_settings(db),
                interval=float(getattr(args, "llm_min_interval_seconds", 0) or 0),
                cooldown=float(getattr(args, "llm_429_cooldown_seconds", 0) or 0),
            )
            return await _run_session(args, db, suite, kb_id, baseline, smoke, pacer,
                                      baseline_provenance=provenance, skipped_relative_metrics=skipped)


def _install_llm_pacing(stack, runtime: dict[str, Any], *, interval: float, cooldown: float):
    """Space candidate and Judge calls and back off after a 429 (same pacer as resume_eval).

    Both usually go through one gateway; a 95-case strict run lost everything
    to one 429 after the provider's three quick retries (2026-09-24).
    """

    if interval <= 0 and cooldown <= 0:
        return None
    from app.evaluation.provider_pacing import EvaluationRequestPacer
    from app.providers.openai_compatible import use_llm_http_hooks

    routes: dict[str, set[str]] = {}
    for base_url, model in (
        (runtime.get("llm_base_url"), runtime.get("llm_model")),
        (settings.eval_judge_base_url, settings.eval_judge_model),
    ):
        if base_url and model:
            routes.setdefault(str(base_url).rstrip("/") + "/chat/completions", set()).add(str(model))
    pacer = EvaluationRequestPacer(
        routes, interval_seconds=interval, cooldown_seconds=cooldown,
        secrets=(str(runtime.get("llm_api_key") or ""), settings.eval_judge_api_key or ""),
    )
    stack.enter_context(use_llm_http_hooks(pacer.hooks()))
    return pacer


def _pacing_summary(pacer) -> dict[str, Any] | None:
    if pacer is None:
        return None
    statuses = [record.get("http_status") for record in pacer.records]
    return {
        "min_interval_seconds": pacer.interval_seconds,
        "http_429_cooldown_seconds": pacer.cooldown_seconds,
        "requests": len(statuses),
        "http_429": sum(1 for status in statuses if status == 429),
        "http_5xx": sum(1 for status in statuses if isinstance(status, int) and status >= 500),
        "pacing_wait_ms": round(pacer.wait_ms),
    }


async def _run_eval_for_suite(
    db, kb, suite: EvaluationSuite, baseline, agent_metrics, agent_cost, smoke, runtime,
    answer_profile: str | None = None,
    baseline_provenance: dict[str, Any] | None = None,
    skipped_relative_metrics: dict[str, str] | None = None,
):
    return await run_eval(
        db,
        kb.id,
        # The answer profile only reaches the engine; its prompt manifest, and
        # so the fingerprint, follows the engine.
        rag_engine=RagExecutionEngine(answer_profile=answer_profile),
        run_generation=True,
        suite_name=suite.suite_name,
        dataset_version=suite.version,
        strict_judge=True,
        baseline_metrics=baseline,
        baseline_selection="none" if smoke else "explicit",
        baseline_provenance=baseline_provenance,
        gate_skipped_relative_metrics=skipped_relative_metrics,
        agent_metrics=agent_metrics,
        dataset_identity_override={
            # A smoke run is a different dataset: it must never be
            # compared with, or mistaken for, a full run.
            "suite_name": suite.suite_name + ("-smoke" if smoke else ""),
            "dataset_version": suite.version,
            # Stored in a 64-character column: derive, do not append.
            "dataset_hash": (
                hashlib.sha256(f"{suite.dataset_hash}#smoke{smoke}".encode()).hexdigest()
                if smoke else suite.dataset_hash
            ),
        },
        extra_cost=agent_cost,
        runtime_settings_override=runtime,
        **(
            {"business_date": date.fromisoformat(suite.business_date)}
            if suite.business_date
            else {}
        ),
    )


def _unfinished_payload(
    suite: EvaluationSuite,
    exc: Exception,
    *,
    agent_cases: list,
    smoke: int,
    pacer,
    skipped_cases: list[dict[str, Any]],
    fixture_notes: list,
) -> dict[str, Any]:
    """Keep what a strict run computed when scoring stops it; never a candidate.

    ``run_eval`` hands over the metrics and per-question details with the
    error. Without this, one answer that cites nothing threw away a whole
    95-case run (2026-09-24). The gate stays failed; this is failure analysis
    for the owner (plan 3.11), not a relaxed threshold.
    """

    details = [dict(detail) for detail in exc.details]
    by_question = {detail.get("question_id"): detail for detail in details}
    incomplete = []
    for row in getattr(exc, "incomplete", []) or []:
        detail = by_question.get(row.get("question_id"), {})
        case = _case_for_detail(suite, detail)
        incomplete.append({
            "case_id": case.get("case_id"),
            "category": case.get("category"),
            "expected_outcome": case.get("expected_outcome"),
            **row,
            "predicted_refusal": detail.get("predicted_refusal"),
            "verification_status": detail.get("verification_status"),
            "cited_chunk_ids": detail.get("cited_chunk_ids"),
            "generation_context_count": detail.get("generation_context_count"),
        })
    code = getattr(exc, "code", None) or str(exc)
    payload: dict[str, Any] = {
        "status": "failed",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "suite": {
            "name": suite.suite_name,
            "version": suite.version,
            "dataset_hash": suite.dataset_hash,
            "corpus_sha256": suite.corpus_sha256,
            **({"split": suite.split} if suite.split else {}),
        },
        "run_id": None,
        "error": code,
        "metrics": exc.metrics,
        "metric_observations": metric_observations(
            details, planned_cases=min(smoke, len(suite.rag_cases) - len(skipped_cases))
            if smoke else len(suite.rag_cases) - len(skipped_cases),
        ),
        "gate": {"status": "failed", "failures": [{"reason": code, "incomplete_cases": len(incomplete)}]},
        "cases": [asdict(case) for case in agent_cases] + [
            asdict(CaseResult(row["case_id"] or "rag-unknown", "rag", "failed",
                              "unscored=" + ",".join(row.get("missing") or [])))
            for row in incomplete
        ],
        "candidate": {"written": False, "reason": code},
        "failure_analysis": {
            "kind": "quality" if getattr(exc, "quality_only", False) else "evaluation",
            "incomplete": incomplete,
            "questions": details,
        },
    }
    if smoke:
        payload["smoke"] = smoke
    if pacer is not None:
        payload["request_pacing"] = _pacing_summary(pacer)
    if fixture_notes:
        payload["fixture_notes"] = fixture_notes
    if suite.multi_document:
        payload["category_metrics"] = _category_metrics(suite, details)
        payload["skipped_cases"] = skipped_cases
        payload["spot_check"] = _spot_check(suite, details, seed=f"unfinished:{suite.dataset_hash}")
    return payload


async def _run_session(args, db, suite: EvaluationSuite, kb_id, baseline, smoke: int, pacer,
                       *, baseline_provenance=None, skipped_relative_metrics=None):
    skipped_cases: list[dict[str, Any]] = []
    runtime = candidate_runtime(await get_effective_settings(db))
    rag_cases = suite.rag_cases
    if suite.multi_document:
        rag_cases, skipped_cases = selected_rag_cases(suite, _runtime_capabilities(runtime))
        if smoke:
            rag_cases = smoke_cases(rag_cases, smoke)
    if not smoke:
        skipped_relative_metrics = _relative_checks_for_case_selection(
            baseline_provenance or {}, rag_cases, skipped_relative_metrics,
        )
    kb, actor, fixture_notes = await _ensure_fixture(db, suite, kb_id, bootstrap=args.bootstrap)
    if suite.multi_document:
        resolved = await _sync_document_anchored_cases(db, kb.id, suite, rag_cases)
    else:
        resolved = await _sync_rag_cases(db, kb.id, suite)
    agent_metrics, agent_cases, agent_cost = await _run_agent_cases(
        db, kb=kb, actor=actor, suite=suite
    )
    if agent_cost > settings.eval_max_cost_usd:
        raise RealEvaluationError("eval_max_cost_exceeded")
    try:
        run = await _run_eval_for_suite(
            db, kb, suite, baseline, agent_metrics, agent_cost, smoke, runtime,
            answer_profile=args.answer_profile,
            baseline_provenance=baseline_provenance,
            skipped_relative_metrics=skipped_relative_metrics,
        )
    except (EvalMetricIncompleteError, EvalScoringError) as exc:
        return _unfinished_payload(
            suite, exc, agent_cases=list(agent_cases), smoke=smoke, pacer=pacer,
            skipped_cases=skipped_cases, fixture_notes=fixture_notes,
        ), 1
    run.detail = {
        **(run.detail or {}),
        "suite": {
            "manifest": suite.path.name,
            "corpus_sha256": suite.corpus_sha256,
            # Multi-document suites resolve anchors per run; this maps each
            # case to the fixture documents its anchors name.
            ("anchor_documents" if suite.multi_document else "resolved_chunk_ids"): resolved,
            **({"split": suite.split} if suite.split else {}),
            **({"skipped_cases": skipped_cases} if skipped_cases else {}),
            **({"fixture_notes": fixture_notes} if fixture_notes else {}),
        },
    }
    await db.commit()
    case_results = list(agent_cases)
    for detail in (run.detail or {}).get("questions", []):
        case_id = next(
            (
                case["case_id"]
                for case in suite.rag_cases
                if case["question"] == detail.get("question")
            ),
            "rag-unknown",
        )
        case = next(
            (case for case in suite.rag_cases if case["case_id"] == case_id),
            None,
        )
        if case and case.get("expected_outcome") == "refusal":
            failures = [] if detail.get("expected_refusal") == detail.get("predicted_refusal") else ["refusal_mismatch"]
            if detail.get("answer_correctness") is None:
                failures.append("answer_correctness")
        else:
            failures = [
                name
                for name in ("answer_correctness", "citation_accuracy", "faithfulness")
                if detail.get(name) is None
            ]
        case_results.append(
            CaseResult(
                case_id,
                "rag",
                "passed" if not failures else "failed",
                "missing=" + ",".join(failures) if failures else "",
            )
        )
    payload = {
        "status": "passed" if (run.gate or {}).get("status") == "passed" else "failed",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "suite": {
            "name": suite.suite_name,
            "version": suite.version,
            "dataset_hash": suite.dataset_hash,
            "corpus_sha256": suite.corpus_sha256,
        },
        "run_id": str(run.id),
        "metrics": run.metrics,
        "metric_observations": metric_observations(
            list((run.detail or {}).get("questions", [])), planned_cases=len(rag_cases),
        ),
        "comparison": run.comparison,
        "baseline_provenance": baseline_provenance,
        "gate": run.gate,
        "cases": [asdict(case) for case in case_results],
    }
    if smoke:
        payload["smoke"] = smoke
    if pacer is not None:
        payload["request_pacing"] = _pacing_summary(pacer)
    if suite.multi_document:
        questions = list((run.detail or {}).get("questions", []))
        payload["category_metrics"] = _category_metrics(suite, questions)
        payload["skipped_cases"] = skipped_cases
    if args.write_candidate and payload["status"] != "passed":
        # No candidate from a failing gate, but the owner still gets the
        # per-case bundle to analyse the failures (plan 3.11: report, do
        # not loosen thresholds).
        bundle = _review_bundle(
            run, suite, payload=payload, agent_cases=list(agent_cases),
            fingerprint=_runtime_fingerprint(run, suite),
        )
        bundle["candidate_written"] = False
        bundle_json, bundle_md = _review_paths(Path(args.output_dir).resolve())
        bundle_json.write_text(
            json.dumps(bundle, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
        )
        _write_review_markdown(bundle_md, bundle)
        payload["candidate"] = {"written": False, "reason": "cannot_write_failing_candidate"}
        payload["review_bundle"] = {"json": str(bundle_json), "markdown": str(bundle_md)}
        return payload, 1
    if args.write_candidate:
        fingerprint = _runtime_fingerprint(run, suite)
        candidate_payload: dict[str, Any] = {
            # 生成动作永不自行批准。approved 只能由独立 promotion 命令在
            # owner decision 通过后翻转。
            "approved": False,
            "kind": CANDIDATE_KIND,
            "suite": suite.suite_name,
            "version": suite.version,
            "dataset_hash": suite.dataset_hash,
            "corpus_sha256": suite.corpus_sha256,
            **({"split": suite.split} if suite.split else {}),
            "metrics": run.metrics,
            "source_run_id": str(run.id),
            "generated_at": payload["generated_at"],
            "candidate_provider": run.candidate_provider,
            "candidate_model": run.candidate_model,
            "judge_provider": run.judge_provider,
            "judge_model": run.judge_model,
            "prompt_manifest": run.prompt_manifest,
            "tool_schema_version": run.tool_schema_version,
            "tool_schema_hash": run.tool_schema_hash,
            "runtime_fingerprint": fingerprint,
            "scoring_contract": _scoring_contract(),
            "comparison_contract": {
                **_comparison_contract(suite),
                "applicable_case_ids": sorted(case["case_id"] for case in rag_cases),
                **({"excluded_case_ids": sorted(row["case_id"] for row in skipped_cases)}
                   if skipped_cases else {}),
            },
            "baseline_provenance": baseline_provenance,
            "gate": run.gate,
        }
        candidate_payload["candidate_hash"] = candidate_content_hash(candidate_payload)
        candidate_path = Path(args.candidate).resolve()
        candidate_path.parent.mkdir(parents=True, exist_ok=True)
        candidate_path.write_text(
            json.dumps(candidate_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        payload["candidate"] = {
            "path": str(candidate_path),
            "candidate_hash": candidate_payload["candidate_hash"],
            "approved": False,
        }
        bundle = _review_bundle(
            run,
            suite,
            payload=payload,
            agent_cases=list(agent_cases),
            fingerprint=fingerprint,
        )
        bundle["candidate_hash"] = candidate_payload["candidate_hash"]
        bundle_json, bundle_md = _review_paths(Path(args.output_dir).resolve())
        bundle_json.write_text(
            json.dumps(bundle, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        _write_review_markdown(bundle_md, bundle)
        payload["review_bundle"] = {"json": str(bundle_json), "markdown": str(bundle_md)}
    return payload, 0 if payload["status"] == "passed" else 1


def _args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="strict real-provider evaluation gate")
    parser.add_argument("--suite", default=str(DEFAULT_SUITE))
    parser.add_argument(
        "--split",
        choices=("dev", "holdout"),
        help="split of a multi-document suite; the split is part of the dataset identity",
    )
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    parser.add_argument("--kb-id")
    parser.add_argument("--bootstrap", action="store_true")
    parser.add_argument(
        "--write-candidate",
        action="store_true",
        help="write an unapproved candidate baseline plus a per-case review bundle",
    )
    parser.add_argument("--rebaseline", action="store_true",
                        help="explicitly rebuild scoring baseline; requires --write-candidate")
    parser.add_argument("--baseline-suite",
                        help="original suite manifest proving rubric-only changes for --rebaseline")
    parser.add_argument("--candidate", default=str(DEFAULT_CANDIDATE))
    parser.add_argument("--llm-min-interval-seconds", type=float, default=0.0,
                        help="space candidate and Judge LLM calls by at least this many seconds")
    parser.add_argument("--llm-429-cooldown-seconds", type=float, default=0.0,
                        help="after a 429, hold further LLM calls for this many seconds")
    parser.add_argument(
        "--smoke",
        type=int,
        default=0,
        help="multi-document suites: run only N cases spread over the categories (never a candidate)",
    )
    parser.add_argument(
        "--answer-profile",
        choices=sorted(ANSWER_PROFILES),
        help="internal answer profile for a comparison run (default: the production default)",
    )
    parser.add_argument("--skip-preflight", action="store_true")
    parser.add_argument("--allow-existing-fingerprints", action="store_true")
    parser.add_argument("--output-dir", default=str(ROOT / "artifacts" / "real-provider-eval"))
    # 旧 flag 会直接写 approved=true，与 candidate → 人工评审 → promotion 的
    # 治理契约冲突；保留为显式失败而不是静默忽略。
    parser.add_argument("--write-baseline", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.rebaseline and (not args.write_candidate or args.smoke):
        parser.error("--rebaseline requires --write-candidate and cannot use --smoke")
    if args.baseline_suite and not args.rebaseline:
        parser.error("--baseline-suite requires --rebaseline")
    if args.write_baseline:
        parser.error(
            "--write-baseline was removed; use --write-candidate and then "
            "python -m scripts.promote_eval_baseline after an owner decision"
        )
    return args


async def main() -> int:
    args = _args()
    output_paths = _output_paths(Path(args.output_dir).resolve())
    payload: dict[str, Any]
    status = 1
    try:
        payload, status = await _run(args)
    except Exception as exc:
        payload = {
            "status": "failed",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "error": _safe_error(exc),
            "gate": {"status": "failed", "failures": [{"reason": str(exc)}]},
            "cases": [],
        }
        print(payload["error"], file=sys.stderr)
    finally:
        await engine.dispose()
    output_paths[0].write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    _write_markdown(output_paths[1], payload)
    _write_junit(output_paths[2], payload)
    print(json.dumps({"status": payload["status"], "report": str(output_paths[0])}, ensure_ascii=False))
    return status


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
