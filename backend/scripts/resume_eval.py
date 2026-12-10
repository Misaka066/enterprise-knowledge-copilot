"""Inspect or run synthetic RAG ablations through the existing evaluation engine.

Inspect/validate are standard-library-only and never load app configuration.
Run defaults to deterministic dev providers and requires an explicitly confirmed
new loopback test database. All groups reuse one ingestion for the selected split.
Real runs require a separate opt-in, bounded estimates and production provider
pricing/connection validation before any paid call. An independent Judge is the
default; explicit same-model judging is labelled as non-independent evidence.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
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
    ResumeDatasetError,
    load_resume_dataset,
    resolve_case_anchors,
)


GROUPS = {
    "vector": {"label": "A", "retrieval_mode": "vector", "rerank": False,
               "enable_verifier": True, "enable_regenerate": True},
    "hybrid": {"label": "C", "retrieval_mode": "hybrid", "rerank": False,
               "enable_verifier": True, "enable_regenerate": True},
    "hybrid_rerank": {"label": "D", "retrieval_mode": "hybrid", "rerank": True,
                      "enable_verifier": True, "enable_regenerate": True},
    "hybrid_no_verifier": {"label": "C-verifier-off", "retrieval_mode": "hybrid", "rerank": False,
                           "enable_verifier": False, "enable_regenerate": True},
    "hybrid_no_regenerate": {"label": "C-regenerate-off", "retrieval_mode": "hybrid", "rerank": False,
                             "enable_verifier": True, "enable_regenerate": False},
}
DEFAULT_GROUPS = "vector,hybrid,hybrid_no_verifier,hybrid_no_regenerate"
METRICS_POLICY_VERSION = "execution-quality-v2"
SAFETY_FAILURE_REASONS = frozenset({
    "budget_exhausted", "model_budget_exhausted", "workspace_budget_circuit_open",
    "user_budget_exhausted", "user_budget_overdraft_exhausted", "eval_max_cost_exceeded",
    "eval_cost_unavailable", "ModelPricingConfigurationError",
})
METRIC_KEYS = (
    "recall_at_k", "hit_at_k", "ndcg_at_k", "mrr", "answer_correctness", "citation_accuracy",
    "citation_coverage", "faithfulness", "answer_relevancy", "context_precision",
    "evidence_discounted_coverage_at_k",
)
SAFE_RUNTIME_KEYS = (
    "llm_provider", "llm_model", "embedding_provider", "embedding_model", "embedding_dim",
    "rerank_provider", "rerank_model", "vector_top_k", "keyword_top_k", "rrf_k", "rerank_top_k",
    "enable_verifier", "enable_regenerate", "enable_query_rewrite", "enable_llm_contextualizer",
    "enable_agentic", "enable_graphrag", "max_generation_context_chunks", "llm_max_output_tokens",
    "parser_profile", "max_daily_model_cost", "llm_pricing_mode", "llm_input_cost_per_million",
    "llm_output_cost_per_million",
    "provider_resilience_enabled",
)


class HarnessError(ValueError):
    pass


class CaseInterrupted(RuntimeError):
    def __init__(self, result: dict) -> None:
        super().__init__("case_interrupted")
        self.result = result


def finite_positive(value: float, name: str) -> float:
    if not math.isfinite(value) or value <= 0:
        raise HarnessError(f"{name}_must_be_finite_positive")
    return value


def validate_run_arguments(args: argparse.Namespace) -> dict:
    if args.repeats < 1 or (args.max_cases is not None and args.max_cases < 1):
        raise HarnessError("repeats_and_max_cases_must_be_positive")
    parsed = urlsplit(args.test_database_url)
    database = parsed.path.removeprefix("/")
    if parsed.scheme != "postgresql+asyncpg" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise HarnessError("only_explicit_loopback_postgresql_test_database_is_allowed")
    if not re.fullmatch(r"rag_resume_[a-z0-9_]*test", database) or args.confirm_new_test_db != database:
        raise HarnessError("confirm_new_test_db_must_match_dedicated_rag_resume_test_database")
    if parsed.query or parsed.fragment:
        raise HarnessError("database_url_query_and_fragment_not_allowed")
    if args.mode == "dev" and "hybrid_rerank" in args.group_names:
        raise HarnessError("D_requires_real_reranker_do_not_relabel_dev_overlap_as_real_rerank")
    if args.mode == "real":
        if not args.allow_real_providers:
            raise HarnessError("real_provider_explicit_opt_in_required")
        for name in ("max_cost_usd", "case_cost_reserve_usd", "ingestion_cost_reserve_usd"):
            finite_positive(getattr(args, name), name)
    finite_positive(args.case_timeout, "case_timeout")
    for name in ("llm_min_interval_seconds", "llm_429_cooldown_seconds"):
        value = getattr(args, name)
        if not math.isfinite(value) or value < 0:
            raise HarnessError(f"{name}_must_be_finite_nonnegative")
    if args.stop_after_consecutive_failures < 0:
        raise HarnessError("stop_after_consecutive_failures_must_be_nonnegative")
    if args.initial_consecutive_failures < 0:
        raise HarnessError("initial_consecutive_failures_must_be_nonnegative")
    return {"host": parsed.hostname, "port": parsed.port or 5432, "database": database}


def group_runtime(base: dict, name: str) -> dict:
    group = GROUPS[name]
    return {**base, "enable_verifier": group["enable_verifier"],
            "enable_regenerate": group["enable_regenerate"],
            "rerank_provider": base["rerank_provider"] if group["rerank"] else "none"}


def real_capabilities(groups: list[str]) -> tuple[str, ...]:
    return ("llm", "embedding", "rerank") if any(GROUPS[name]["rerank"] for name in groups) else ("llm", "embedding")


def validate_real_runtime(
    runtime: dict, judge: dict, *, groups: list[str], independent_judge: bool = True
) -> None:
    for capability in real_capabilities(groups):
        provider = str(runtime.get(f"{capability}_provider") or "")
        model = str(runtime.get(f"{capability}_model") or "")
        if provider in {"", "none", "dev"} or not model or model.startswith("dev-"):
            raise HarnessError(f"real_{capability}_configuration_required")
    if judge.get("llm_provider") in {None, "", "none", "dev"} or not judge.get("llm_model"):
        raise HarnessError("real_independent_judge_required")
    same_model = str(judge["llm_model"]).casefold() == str(runtime["llm_model"]).casefold()
    if independent_judge and same_model:
        raise HarnessError("judge_must_use_a_different_model")
    if not independent_judge and any(judge.get(key) != runtime.get(key) for key in (
        "llm_provider", "llm_model", "llm_base_url",
    )):
        raise HarnessError("same_model_judge_must_match_candidate_provider_and_model")


def validate_real_pricing(pricing: dict, provider: str, capability: str) -> None:
    if provider in {"ollama", "local_bge"}:
        return
    amounts = [Decimal(str(pricing.get(key, 0))) for key in ("input_price", "output_price", "request_price")]
    if any(not value.is_finite() or value < 0 for value in amounts) or sum(amounts) <= 0:
        raise HarnessError(f"real_{capability}_positive_pricing_required")


def selected_cases(dataset, args: argparse.Namespace) -> list[dict]:
    if not args.case_ids:
        return dataset.select(args.split, args.max_cases)
    if args.max_cases is not None:
        raise HarnessError("case_ids_and_max_cases_are_mutually_exclusive")
    requested = {value.strip() for value in args.case_ids.split(",") if value.strip()}
    rows = dataset.select(args.split)
    if not requested or requested - {row["case_id"] for row in rows}:
        raise HarnessError("case_ids_must_belong_to_selected_split")
    return [row for row in rows if row["case_id"] in requested]


def plan_run(dataset, args: argparse.Namespace) -> dict:
    cases = selected_cases(dataset, args)
    executions = len(cases) * len(args.group_names) * args.repeats
    estimated = (Decimal(executions) * Decimal(str(args.case_cost_reserve_usd))
                 + Decimal(str(args.ingestion_cost_reserve_usd)) if args.mode == "real" else Decimal(0))
    if args.mode == "real" and estimated > Decimal(str(args.max_cost_usd)):
        raise HarnessError("planned_case_and_ingestion_estimates_exceed_max_cost_usd")
    return {
        "split": args.split, "available_cases": len(dataset.select(args.split)),
        "selected_cases": len(cases), "categories": dict(Counter(row["category"] for row in cases)),
        "case_ids": [row["case_id"] for row in cases], "repeats": args.repeats,
        "groups": {name: GROUPS[name] for name in args.group_names},
        "planned_executions": executions,
        "documents": len([doc for doc in dataset.documents if doc["split"] == args.split]),
        "admission_estimate_usd": float(estimated), "max_cost_usd": args.max_cost_usd if args.mode == "real" else 0,
        "cost_guard": "existing provider reservation ledger plus case-boundary cumulative checks",
        "max_cost_scope": "cumulative dedicated test-database ledger; fixture reuse does not reset prior spend",
        "reserve_semantics": "operator estimate for admission, not a per-case billing guarantee",
        "order": "repeat, case, group; deterministic and shared corpus",
        "failure_policy": args.failure_policy,
        "metrics_policy_version": METRICS_POLICY_VERSION,
    }


def check_frozen_run(args, dataset, runtime: dict | None = None) -> dict | None:
    """An optional immutable study manifest guards each paid case boundary."""
    if not args.freeze_file:
        return None
    path = Path(args.freeze_file)
    raw = path.read_bytes()
    freeze = json.loads(raw)
    if (freeze.get("dataset_sha256") != dataset.manifest["dataset_sha256"]
            or freeze.get("metrics_policy_version") != METRICS_POLICY_VERSION
            or freeze.get("repeats") != args.repeats
            or not set(args.group_names).issubset(freeze.get("groups", []))):
        raise HarnessError("study_manifest_mismatch")
    if not freeze.get("run_id") or not freeze.get("files"):
        raise HarnessError("study_manifest_incomplete")
    for relative, expected in freeze["files"].items():
        source = (ROOT / relative).resolve()
        if not source.is_relative_to(ROOT) or not source.is_file():
            raise HarnessError("study_source_missing")
        if hashlib.sha256(source.read_bytes()).hexdigest() != expected:
            raise HarnessError("study_source_changed")
    if runtime is not None:
        observed = json.loads(json.dumps({key: runtime.get(key) for key in freeze.get("runtime", {})}, default=str))
        if observed != freeze.get("runtime", {}):
            raise HarnessError("study_runtime_changed")
        if freeze.get("pricing"):
            from app.observability.budget import resolve_runtime_pricing
            for capability, expected in freeze["pricing"].items():
                quote = resolve_runtime_pricing(runtime, runtime[f"{capability}_provider"],
                    runtime[f"{capability}_model"], "eval_generation" if capability == "llm" else "embedding")
                if {key: str(value) for key, value in quote.items()} != expected:
                    raise HarnessError("study_pricing_changed")
    return {"run_id": freeze["run_id"], "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "metrics_policy_version": METRICS_POLICY_VERSION}


def annotate_case_result(row: dict) -> None:
    """Execution success is separate from a failed or incomplete quality result."""
    if row["status"] == "not_run":
        row.update(execution_status="not_run", quality_status="unscored", failure_kind=None)
        return
    verification_reason = row.get("verification_reason")
    safety_reason = next((reason for reason in (row.get("reason"), verification_reason)
                          if reason in SAFETY_FAILURE_REASONS), None)
    if verification_reason in {"verifier_unavailable", "generation_failed", "call_limit_reached"}:
        if row.get("reason") and row["reason"] != verification_reason:
            row["scoring_failure_reason"] = row["reason"]
        row.update(status="failed", failure_kind="infrastructure")
        row["reason"] = verification_reason
    if safety_reason:
        row.update(status="failed", failure_kind="safety")
        if row.get("reason") and row["reason"] != safety_reason:
            row.setdefault("scoring_failure_reason", row["reason"])
            row["engine_failure_reason"] = row["reason"]
        row["reason"] = safety_reason
    if row["status"] == "failed":
        row.setdefault("failure_kind", "evaluation" if row.get("failure_phase") == "judge_or_persistence"
                       else "infrastructure")
        quality_only = row["failure_kind"] == "quality"
        row["execution_status"] = "completed" if quality_only else "failed"
        row["quality_status"] = "failed" if quality_only else "unscored_or_partial"
    else:
        quality_failed = (row.get("metrics", {}).get("answer_correctness") == 0
                          or (row.get("verification_status") == "unsupported"
                              and not row.get("expected_refusal")))
        row.update(execution_status="completed", quality_status="failed" if quality_failed else "scored",
                   failure_kind="quality" if quality_failed else None)
    reasons = row.setdefault("metric_unscored_reasons", {})
    for name in METRIC_KEYS:
        if row.get("metrics", {}).get(name) is None:
            reasons.setdefault(name, "not_scored")


def stop_after_case(row: dict, consecutive: int, args) -> tuple[int, str | None]:
    if row.get("failure_kind") == "safety":
        return consecutive, row.get("reason") or "safety_failure"
    counted = row["status"] == "failed" and (
        args.failure_policy == "all" or row.get("failure_kind") != "quality"
    )
    consecutive = consecutive + 1 if counted else 0
    reason = ("consecutive_failure_limit" if args.stop_after_consecutive_failures
              and consecutive >= args.stop_after_consecutive_failures else None)
    return consecutive, reason


def protected_output(path: Path) -> Path:
    path = path.resolve()
    if not path.is_relative_to(ROOT) or path.is_relative_to(BACKEND / "evals"):
        raise HarnessError("output_must_stay_in_workspace_and_outside_protected_evals")
    return path


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n")
    temporary.replace(path)


def summary(rows: list[dict], planned: int) -> dict:
    successful = [row for row in rows if row["status"] == "completed"]
    observed = [row for row in rows if row["status"] != "not_run"]
    metrics = {}
    for key in METRIC_KEYS:
        values = [row["metrics"][key] for row in observed
                  if row.get("metrics", {}).get(key) is not None]
        metrics[key] = {"mean": sum(values) / len(values) if values else None,
                        "scored": len(values), "unscored": planned - len(values)}
    def latency(name: str, selected: list[dict]) -> dict:
        values = sorted(row[name] for row in selected if row.get(name) is not None)
        return {"count": len(values), **{
            label: values[max(0, math.ceil(len(values) * q) - 1)] if values else None
            for label, q in (("p50", .5), ("p95", .95), ("p99", .99))
        }}
    refusal_rows = [row for row in rows if isinstance(row.get("semantic_refusal"), bool)]
    expected_refusals = sum(row.get("expected_refusal", False) for row in refusal_rows)
    predicted_refusals = sum(row["semantic_refusal"] for row in refusal_rows)
    correct_refusals = sum(row.get("expected_refusal", False) and row["semantic_refusal"]
                          for row in refusal_rows)
    return {
        "planned": planned, "attempted": sum(row["status"] != "not_run" for row in rows),
        "completed": len(successful), "failed": sum(row["status"] == "failed" for row in rows),
        "not_run": planned - sum(row["status"] != "not_run" for row in rows),
        "execution_completed": sum(row.get("execution_status", row["status"]) == "completed" for row in rows),
        "execution_failed": sum(row.get("execution_status", row["status"]) == "failed" for row in rows),
        "quality_failed": sum(row.get("quality_status") == "failed" for row in rows),
        "failure_kinds": dict(Counter(row.get("failure_kind") or "legacy_unclassified" for row in observed
                                       if row["status"] == "failed")),
        "metric_unscored_reasons": {key: dict(Counter(
            "not_run" if row["status"] == "not_run" else row.get("metric_unscored_reasons", {}).get(key, "not_scored")
            for row in rows if row.get("metrics", {}).get(key) is None
        )) for key in METRIC_KEYS},
        "failure_reasons": dict(Counter(row.get("reason", "unknown") for row in rows
                                        if row["status"] == "failed")),
        "metrics": metrics,
        "passage_ndcg_unscored_reasons": dict(Counter(
            row["status"] if row["status"] != "completed" else (row.get("passage_ndcg_unscored_reason") or "unscored")
            for row in rows if row.get("metrics", {}).get("ndcg_at_k") is None
        )),
        "success_latency_ms": {key: latency(key, successful) for key in (
            "first_token_latency_ms", "engine_latency_ms", "judge_latency_ms", "case_latency_ms",
            "response_completion_latency_ms", "scoring_latency_ms")},
        "failure_latency_ms": latency("case_latency_ms", [row for row in rows if row["status"] == "failed"]),
        "refusal": {"scored": len(refusal_rows), "unscored": planned - len(refusal_rows),
                    "expected_planned": sum(row.get("expected_refusal", False) for row in rows),
                    "expected": expected_refusals, "predicted": predicted_refusals,
                    "correct": correct_refusals,
                    "coverage": len(refusal_rows) / planned if planned else None,
                    "precision": (correct_refusals / predicted_refusals if predicted_refusals else 1.0)
                    if len(refusal_rows) == planned else None,
                    "recall": (correct_refusals / expected_refusals if expected_refusals else 1.0)
                    if len(refusal_rows) == planned else None},
    }


class ObservedEngine:
    """Only inject history and observe the production engine; never synthesize answers."""

    def __init__(self, engine: Any, history: list[dict]) -> None:
        self.engine, self.history = engine, history
        self.completed = None
        self.engine_ms = self.first_token_ms = self.finished_at = None
        self.engine_meter = self.judge_meter = None
        self.context_limit = self.context_count = None
        self.drafts: list[str] = [""]
        self.verifications: list[dict] = []

    async def stream(self, request):
        from app.observability.execution_meter import current_execution_meter
        from app.rag.execution import RagCompleted, RagDelta, RagCorrectionStart, RagVerification

        self.judge_meter = current_execution_meter()
        self.context_limit = request.runtime_settings.get("max_generation_context_chunks", 6)
        started = time.perf_counter()
        try:
            async for event in self.engine.stream(replace(request, history=[dict(row) for row in self.history])):
                self.engine_meter = current_execution_meter()
                if isinstance(event, RagDelta) and event.delta and self.first_token_ms is None:
                    self.first_token_ms = (time.perf_counter() - started) * 1000
                if isinstance(event, RagDelta) and event.provisional:
                    self.drafts[-1] += event.delta
                if isinstance(event, RagCorrectionStart):
                    self.drafts.append("")
                if isinstance(event, RagVerification):
                    self.verifications.append(asdict(event))
                if isinstance(event, RagCompleted):
                    self.completed = event
                    self.context_count = len(event.candidates)
                yield event
        finally:
            self.finished_at = time.perf_counter()
            self.engine_ms = (self.finished_at - started) * 1000


def meter_report(meter) -> dict:
    if meter is None:
        return {"model_calls": None, "cost": None, "calls": []}
    kept = {"purpose", "provider", "model", "capability", "attempt", "token_in", "token_out", "latency_ms",
            "cost", "currency", "cost_basis", "status", "counted"}
    totals = asdict(meter.summary())
    # summary().latency_ms is dynamic wall time since meter creation; observing
    # it after the Judge would incorrectly include the Judge in engine timing.
    totals.pop("latency_ms", None)
    return {**totals, "provider_invocation_latency_ms": sum(row.latency_ms for row in meter.records),
            "calls": [{key: value for key, value in asdict(row).items() if key in kept}
                      for row in meter.records]}


def embedding_runtime_fingerprint(runtime: dict, *, context_fingerprint: str = "") -> str:
    """The production _pipeline_fingerprints embedding component, hash only.

    Its canonical hash function/version come from ingestion. A contract test
    compares this component with _pipeline_fingerprints so new identity inputs
    cannot silently diverge. API keys are intentionally not identity inputs.
    """
    from app.config import settings
    from app.ingestion.pipeline import _EMBEDDING_PIPELINE_VERSION, _fingerprint

    return _fingerprint({
        "version": _EMBEDDING_PIPELINE_VERSION, "context": context_fingerprint,
        "provider_connection_id": runtime.get("embedding_connection_id"),
        "provider": runtime.get("embedding_provider"), "model": runtime.get("embedding_model"),
        "dim": runtime.get("embedding_dim", settings.embedding_dim),
        "base_url": runtime.get("embedding_base_url", ""),
    })


def validate_embedding_reuse(chunks, runtime: dict) -> None:
    from app.ingestion.pipeline import _PIPELINE_METADATA_KEY

    for chunk in chunks:
        metadata = (chunk.block_metadata or {}).get(_PIPELINE_METADATA_KEY, {})
        context_fingerprint = metadata.get("context_fingerprint")
        recorded = metadata.get("embedding_fingerprint")
        if not context_fingerprint or not recorded:
            raise HarnessError("fixture_production_embedding_fingerprint_missing")
        if recorded != embedding_runtime_fingerprint(runtime, context_fingerprint=context_fingerprint):
            raise HarnessError("fixture_embedding_runtime_fingerprint_mismatch")


async def prepare_fixture(db, dataset, args, runtime, output: Path, target: dict) -> dict:
    from sqlalchemy import func, select, text
    from app.ingestion.pipeline import run_ingestion
    from app.models.chunk import Chunk
    from app.models.document import Document, DocumentVersion
    from app.models.knowledge_base import KnowledgeBase
    from app.models.user import User
    from app.observability.execution_meter import use_execution_meter
    from app.services.workspace_service import get_or_create_personal_workspace

    embedding_identity = {key: runtime[key] for key in ("embedding_provider", "embedding_model", "embedding_dim")}
    embedding_identity["runtime_fingerprint"] = embedding_runtime_fingerprint(runtime)
    if args.reuse_fixture:
        fixture = json.loads(Path(args.reuse_fixture).read_text())
        saved_identity = fixture.get("embedding_identity", {})
        if (fixture.get("target") != target
                or fixture.get("dataset_sha256") != dataset.manifest["dataset_sha256"]
                or fixture.get("split") != args.split or fixture.get("mode") != args.mode
                or any(saved_identity.get(key) != embedding_identity[key]
                       for key in ("embedding_provider", "embedding_model", "embedding_dim"))
                or saved_identity.get("runtime_fingerprint") not in (
                    None, embedding_identity["runtime_fingerprint"])):
            raise HarnessError("fixture_identity_or_embedding_mismatch")
        kb = await db.get(KnowledgeBase, uuid.UUID(fixture["knowledge_base_id"]))
        if kb is None:
            raise HarnessError("fixture_knowledge_base_missing")
        cached_chunks = list(await db.scalars(select(Chunk).where(Chunk.knowledge_base_id == kb.id)))
        # Older manifests lack runtime_fingerprint. Validate their actual stored
        # production chunk fingerprints before upgrading the local manifest.
        validate_embedding_reuse(cached_chunks, runtime)
        fixture["embedding_identity"] = embedding_identity
    else:
        for model in (User, KnowledgeBase, Document):
            if await db.scalar(select(func.count()).select_from(model)):
                raise HarnessError("test_database_not_empty_use_explicit_matching_reuse_fixture")
        if await db.scalar(text("SELECT count(*) FROM model_cost_entries")):
            raise HarnessError("test_database_contains_cost_history")
        actor = User(email=f"resume-eval-{uuid.uuid4().hex}@fixture.invalid", hashed_password="!disabled",
                     display_name="Synthetic evaluation", role="admin", is_active=False)
        db.add(actor)
        await db.flush()
        workspace = await get_or_create_personal_workspace(db, actor.id)
        kb = KnowledgeBase(workspace_id=workspace.id,
                           name=f"resume-fixture-{args.split}-{dataset.manifest['dataset_sha256'][:12]}",
                           description="Synthetic resume evaluation; never production data",
                           embedding_model=runtime["embedding_model"])
        db.add(kb)
        await db.commit()
        fixture = {"target": target, "mode": args.mode, "split": args.split,
                   "dataset_sha256": dataset.manifest["dataset_sha256"],
                   "embedding_identity": embedding_identity, "knowledge_base_id": str(kb.id),
                   "documents": {}, "state": "preparing"}
        write_json(output / "fixture.json", fixture)
    with use_execution_meter(call_limit=10000) as ingestion_meter:
        for source in [doc for doc in dataset.documents if doc["split"] == args.split]:
            existing = fixture["documents"].get(source["document_id"])
            if existing:
                document = await db.get(Document, uuid.UUID(existing["document_id"]))
                version = await db.get(DocumentVersion, uuid.UUID(existing["version_id"]))
                if document is None or version is None or version.file_hash != source["sha256"]:
                    raise HarnessError("fixture_document_missing_or_changed")
                if document.status == "indexed" and document.current_version_id == version.id:
                    continue
            else:
                path = dataset.root / source["path"]
                document = Document(knowledge_base_id=kb.id, filename=path.name,
                                    mime_type="text/markdown", status="parsing")
                db.add(document)
                await db.flush()
                version = DocumentVersion(document_id=document.id, file_path=str(path),
                                          file_hash=source["sha256"], size_bytes=path.stat().st_size,
                                          parser_profile="fast", scan_status="clean")
                db.add(version)
                await db.commit()
                fixture["documents"][source["document_id"]] = {
                    "document_id": str(document.id), "version_id": str(version.id), "sha256": source["sha256"]}
                write_json(output / "fixture.json", fixture)
            result = await run_ingestion(db, document, version_id=version.id, runtime_settings=runtime)
            if result.outcome != "indexed":
                await db.commit()
                raise HarnessError(f"synthetic_ingestion_requires_review:{source['document_id']}:{result.outcome}")
            # Same success promotion as the existing real_provider_eval fixture.
            # Quality/review failures are never force-approved by this harness.
            version.is_current, document.current_version_id, document.status = True, version.id, "indexed"
            await db.commit()
    chunks = list(await db.scalars(select(Chunk).where(Chunk.knowledge_base_id == kb.id)
                                  .order_by(Chunk.document_id, Chunk.seq)))
    validate_embedding_reuse(chunks, runtime)
    reverse_ids = {value["document_id"]: key for key, value in fixture["documents"].items()}
    fixture["chunks"] = [{"id": str(chunk.id), "document_id": reverse_ids[str(chunk.document_id)],
                          "seq": chunk.seq, "content": chunk.content,
                          "content_hash": chunk.content_hash,
                          "embedding_sha256": hashlib.sha256(json.dumps(
                              [float(value) for value in chunk.embedding] if chunk.embedding is not None else []
                          ).encode()).hexdigest(),
                          "embedding_present": chunk.embedding is not None} for chunk in chunks]
    if not chunks or not all(row["embedding_present"] for row in fixture["chunks"]):
        raise HarnessError("fixture_embedding_incomplete")
    fixture["chunk_snapshot_sha256"] = hashlib.sha256(json.dumps(
        [{key: row[key] for key in ("id", "document_id", "seq", "content_hash", "embedding_sha256")}
         for row in fixture["chunks"]],
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    fixture["ingestion_current_run"] = meter_report(ingestion_meter)
    fixture["state"] = "ready"
    write_json(output / "fixture.json", fixture)
    await db.commit()
    return fixture


async def ledger_cost(db, budget_date=None) -> float:
    from sqlalchemy import text
    condition = " WHERE budget_date=:budget_date" if budget_date else ""
    return float(await db.scalar(text(
        "SELECT COALESCE(sum(actual_cost),0) + COALESCE(sum(CASE WHEN status='reserved' THEN reserved_cost ELSE 0 END),0) FROM model_cost_entries" + condition
    ), {"budget_date": budget_date} if budget_date else {}) or 0)


async def record_case_result(db, report: dict, row: dict, spent: float, output: Path) -> None:
    # Checkpoint the actual outcome before a cancellable database observation.
    row["ledger_cost_delta_usd"] = None
    report["results"].append(row)
    report.pop("active_case", None)
    write_json(output / "results.partial.json", report)
    current = await ledger_cost(db)
    row["ledger_observed_total_usd"] = current
    if current < spent:
        write_json(output / "results.partial.json", report)
        raise HarnessError("cumulative_ledger_decreased")
    row["ledger_cost_delta_usd"] = current - spent
    write_json(output / "results.partial.json", report)
    ceiling = report.get("plan", {}).get("max_cost_usd")
    if ceiling and current > ceiling:
        raise HarnessError("cumulative_budget_ceiling_exceeded")


def daily_limit_for_cumulative_budget(
    maximum: float, cumulative: float, today: float, current_limit: float | None = None
) -> float:
    limit = Decimal(str(maximum)) - (Decimal(str(cumulative)) - Decimal(str(today)))
    if limit <= 0:
        raise HarnessError("run_budget_exhausted")
    if current_limit is not None and 0 < current_limit < float(limit):
        limit = Decimal(str(current_limit))
    return float(limit)


def seconds_until_budget_day_end(now: datetime | None = None) -> float:
    local = (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=8)))
    midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    seconds = (midnight - local).total_seconds() - 5
    if seconds <= 0:
        raise HarnessError("budget_day_rollover_too_close")
    return seconds


async def execute_run(dataset, args, output, target, plan):
    if args.mode == "real":
        # Existing provider reservations are daily. Stop before their day rolls
        # over, so a single admitted case cannot silently obtain a fresh bucket.
        budget_date = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8))).date().isoformat()
        deadline = asyncio.timeout(seconds_until_budget_day_end())
        try:
            async with deadline:
                return await run_evaluation(dataset, args, output, target, plan)
        except (TimeoutError, CaseInterrupted):
            # evaluate_one preserves cancelled work in CaseInterrupted, so an
            # expired outer timeout need not surface as TimeoutError.
            # Only this deadline's state proves a budget-day interruption.
            path = output / "report.json"
            if deadline.expired() and path.exists():
                report = json.loads(path.read_text())
                report["interruption"] = {"kind": "budget_day_boundary", "timeout_expired": True,
                                          "budget_date": budget_date, "recorded_at": datetime.now(timezone.utc).isoformat()}
                write_json(path, report)
            raise
    return await run_evaluation(dataset, args, output, target, plan)


def finalize_report(report: dict, args) -> None:
    rows, plan = report["results"], report["plan"]
    per_group = plan["selected_cases"] * args.repeats
    report["groups"] = {name: summary([row for row in rows if row["group"] == name], per_group)
                        for name in args.group_names}
    report["by_category"] = {name: {category: summary([
        row for row in rows if row["group"] == name and row["category"] == category
    ], count * args.repeats) for category, count in plan["categories"].items()} for name in args.group_names}
    report["status"] = "completed" if len(rows) == plan["planned_executions"] and all(
        row["status"] == "completed" for row in rows
    ) else "incomplete"
    all_attempted = len(rows) == plan["planned_executions"] and all(row["status"] != "not_run" for row in rows)
    report["execution_status"] = (
        "completed" if all_attempted and all(row.get("execution_status", row["status"]) == "completed" for row in rows)
        else "completed_with_failures" if all_attempted else "incomplete"
    )
    report["outcomes"] = summary(rows, plan["planned_executions"])
    report["completed_at"] = datetime.now(timezone.utc).isoformat()


def apply_scoring_evidence(result: dict, metrics: dict, detail: dict) -> None:
    result["metrics"] = {
        key: (metrics.get(key) if key in {"recall_at_k", "hit_at_k", "ndcg_at_k", "mrr"}
              else detail.get(key, metrics.get(key))) for key in METRIC_KEYS
    }
    for key in (
        "generated_answer", "retrieved_chunk_ids", "cited_chunk_ids", "predicted_refusal",
        "verification_status", "verification_reason", "rag_path", "rag_route", "rag_corrections",
        "generation_context_limit", "generation_context_count", "passage_ndcg_applicable",
        "passage_ndcg_unscored_reason", "retrieval_scoring", "expected_anchor_count",
        "matched_anchor_count", "anchor_first_hit_ranks", "metric_unscored_reasons",
        "semantic_refusal", "response_completion_latency_ms", "scoring_latency_ms",
        "first_token_may_be_provisional",
    ):
        if key in detail:
            result[key] = detail[key]


async def evaluate_one(db, *, case, group, repeat, fixture, dataset, runtime, args) -> dict:
    from sqlalchemy import select
    from app.models.eval import EvalQuestion
    from app.rag.execution import RagExecutionDependencies, RagExecutionEngine
    from app.retrieval.pipeline import retrieve_many
    from app.services.eval_service import EvalMetricIncompleteError, EvalScoringError, run_eval

    ids, mapping = resolve_case_anchors(case, fixture["chunks"])
    evidence_groups = [anchor["matching_chunk_ids"] for anchor in mapping]
    suite = f"resume:{dataset.manifest['dataset_sha256'][:12]}:{case['case_id']}:{group}"
    question = await db.scalar(select(EvalQuestion).where(EvalQuestion.suite_name == suite))
    if question is None:
        question = EvalQuestion(knowledge_base_id=uuid.UUID(fixture["knowledge_base_id"]),
                                suite_name=suite, case_id=case["case_id"],
                                dataset_version=dataset.manifest["dataset_version"],
                                question=case["question"], expected_answer=case["expected_answer"],
                                question_type="refusal" if case["expected_outcome"] == "refusal" else "business",
                                evidence_anchors=[anchor["quote"] for anchor in case["evidence_anchors"]],
                                expected_chunk_ids=ids)
        db.add(question)
        await db.commit()
    elif question.expected_chunk_ids != ids:
        question.expected_chunk_ids = ids
        await db.commit()
    engine = ObservedEngine(RagExecutionEngine(dependencies=RagExecutionDependencies(
        retrieve_many=partial(
            retrieve_many, retrieval_mode=GROUPS[group]["retrieval_mode"],
            strict_rerank=args.mode == "real" and GROUPS[group]["rerank"],
        )
    )), case.get("history", []))
    result = {"case_id": case["case_id"], "category": case["category"], "split": args.split,
              "group": group, "repeat": repeat, "expected_refusal": case["expected_outcome"] == "refusal",
              "history_turns": len(case.get("history", [])), "anchor_mapping": mapping,
              "expected_chunk_ids": ids, "expected_evidence_groups": evidence_groups,
              "status": "failed", "metrics": {}}
    started = time.perf_counter()
    interrupted = False
    try:
        async with asyncio.timeout(args.case_timeout):
            run = await run_eval(
                db, uuid.UUID(fixture["knowledge_base_id"]), suite_name=suite,
                dataset_version=dataset.manifest["dataset_version"], run_generation=True,
                strict_judge=args.mode == "real", runtime_settings_override=runtime, rag_engine=engine,
                allow_same_model_judge=args.judge_mode == "same-model",
                dataset_identity_override={"dataset_hash": dataset.manifest["dataset_sha256"]},
                expected_evidence_groups={case["case_id"]: evidence_groups},
                baseline_selection="none",
            )
        detail = run.detail["questions"][0]
        result.update(status="completed", eval_run_id=str(run.id))
        apply_scoring_evidence(result, run.metrics, detail)
        if detail.get("verification_reason") in {"generation_failed", "call_limit_reached", "budget_exhausted"}:
            result.update(status="failed", reason=detail["verification_reason"])
    except BaseException as exc:
        await db.rollback()
        interrupted = not isinstance(exc, Exception)
        code = getattr(exc, "code", "") or str(exc)
        result["reason"] = code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,80}", code) else type(exc).__name__
        result["failure_phase"] = "engine" if engine.completed is None else "judge_or_persistence"
        if isinstance(exc, (EvalMetricIncompleteError, EvalScoringError)) and len(exc.details) == 1:
            apply_scoring_evidence(result, exc.metrics, exc.details[0])
            result["failure_kind"] = "quality" if isinstance(exc, EvalMetricIncompleteError) and exc.quality_only else "evaluation"
            if isinstance(exc, EvalMetricIncompleteError):
                result["strict_missing_metrics"] = exc.incomplete
        else:
            # A case timeout keeps cancellation evidence on its cause. Prefer
            # outer evidence and stop at the first valid single-case payload.
            evidence_error, evidence_seen = exc, set()
            while evidence_error is not None and id(evidence_error) not in evidence_seen:
                evidence_seen.add(id(evidence_error))
                partial_details = getattr(evidence_error, "eval_partial_details", None)
                partial_metrics = getattr(evidence_error, "eval_partial_metrics", {})
                if (
                    isinstance(partial_details, list) and len(partial_details) == 1
                    and isinstance(partial_details[0], dict) and isinstance(partial_metrics, dict)
                ):
                    apply_scoring_evidence(result, partial_metrics, partial_details[0])
                    break
                evidence_error = evidence_error.__cause__ or evidence_error.__context__
        if interrupted:
            result["failure_kind"] = "cancelled"
        cause, visited = exc, set()
        while cause is not None and id(cause) not in visited:
            visited.add(id(cause))
            if getattr(cause, "code", None) in SAFETY_FAILURE_REASONS:
                result.update(failure_kind="safety", reason=cause.code)
            response = getattr(cause, "response", None)
            if response is not None:
                result["http_status"] = response.status_code
                result["retry_after"] = response.headers.get("retry-after")
                result["provider_url"] = str(response.request.url).split("?", 1)[0]
                break
            cause = cause.__cause__
    if engine.completed is not None:
        # A failed Judge must not erase the actual candidate's final answer.
        from app.rag.generator import align_citations
        completed = engine.completed
        result["generation_trace"] = {
            "drafts": [draft for draft in engine.drafts if draft],
            "verifications": engine.verifications,
            "tool_calls": completed.tool_calls,
            "messages": completed.messages,
        }
        for key, value in {
            "generated_answer": completed.answer,
            "retrieved_chunk_ids": [str(candidate.chunk_id) for candidate in completed.candidates],
            "cited_chunk_ids": [str(candidate.chunk_id) for candidate in align_citations(
                completed.answer, completed.verification.citations
            )],
            "verification_status": completed.verification.status,
            "verification_reason": completed.verification.reason,
            "rag_route": completed.route,
            "rag_path": completed.execution.get("path"),
            "rag_corrections": completed.execution.get("corrections", 0),
        }.items():
            result.setdefault(key, value)
    result.update(
        first_token_latency_ms=engine.first_token_ms, engine_latency_ms=engine.engine_ms,
        judge_latency_ms=(sum(record.latency_ms for record in engine.judge_meter.records)
                          if engine.judge_meter is not None else None),
        case_latency_ms=(time.perf_counter() - started) * 1000,
        engine_calls=meter_report(engine.engine_meter), judge_calls=meter_report(engine.judge_meter),
        engine_context_limit=engine.context_limit, engine_context_count=engine.context_count,
    )
    annotate_case_result(result)
    if interrupted:
        raise CaseInterrupted(result)
    return result


async def run_evaluation(dataset, args, output: Path, target: dict, plan: dict) -> dict:
    from sqlalchemy import text
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.observability.budget import resolve_runtime_pricing, shanghai_budget_date
    from app.evaluation.provenance import prompt_manifest, tool_schema_identity
    from app.services.eval_service import _judge_runtime, attach_judge_runtime
    from app.services.settings_service import get_effective_settings

    # This CLI exposes no HTTP server. Disable SQL parameter logging directly
    # without imposing unrelated production JWT/Agent credential requirements.
    engine.echo = False
    request_hooks = ExitStack()
    pacer = None
    rows = []
    report = {"schema_version": 2, "mode": args.mode, "target": target, "plan": plan,
              "study_identity": check_frozen_run(args, dataset),
              "metrics_policy_version": METRICS_POLICY_VERSION,
              "initial_consecutive_failures": args.initial_consecutive_failures,
              "final_consecutive_failures": args.initial_consecutive_failures,
              "evidence_scope": "engineering_only_not_real_model_quality" if args.mode == "dev" else "real_provider_experiment",
              "dataset": dataset.inspect(), "results": rows,
              "contracts": {"total": len(dataset.contract_cases), "executed": 0,
                            "status": "pending_behavior_execution",
                            "cases": [{"case_id": row["case_id"], "category": row["category"],
                                       "status": "not_run"} for row in dataset.contract_cases]},
              "baseline_policy": "No protected baseline is read, written, approved or promoted.",
              "retrieval_scoring": {
                  "recall_at_k": "matched positive anchors / positive anchors; any equivalent chunk satisfies an anchor",
                  "ndcg_at_k": "standard unique-gold passage nDCG only when every anchor has exactly one matching chunk; otherwise null",
                  "evidence_discounted_coverage_at_k": "mean over positive anchors of 1/log2(first matching rank+1), zero for an unmatched anchor; range [0,1]; not passage nDCG",
              },
              "prompt_manifest": prompt_manifest(), "tool_schema": tool_schema_identity(),
              "timing_contract": {"first_token_latency_ms": "engine -> first provisional RagDelta; not client HTTP TTFT",
                                  "response_completion_latency_ms": "engine wall time through final delivered RagCompleted",
                                  "scoring_latency_ms": "offline scoring wall time, including pacing and retries; retained on failure",
                                  "engine_latency_ms": "production RagExecutionEngine stream wall time",
                                  "judge_latency_ms": "sum of recorded offline Judge provider invocation times",
                                  "case_latency_ms": "run_eval wall time including offline Judge and EvalRun persistence",
                                  "legacy_p95_latency_ms": "unchanged; existing run_eval field includes offline Judge"}}
    try:
        async with SessionLocal() as db:
            actual_database = await db.scalar(text("SELECT current_database()"))
            if actual_database != target["database"]:
                raise HarnessError("connected_database_identity_mismatch")
            runtime = await get_effective_settings(db)
            runtime.update(embedding_dim=settings.embedding_dim, enable_agentic=False, enable_graphrag=False,
                           graph_auto_build=False, enable_llm_contextualizer=False, parser_profile="fast")
            runtime["max_generation_context_chunks"] = max(1, int(
                runtime.get("max_generation_context_chunks", settings.max_generation_context_chunks) or 6
            ))
            if args.mode == "dev":
                runtime.update(llm_provider="dev", llm_model="dev-llm", llm_base_url="", llm_api_key="",
                               embedding_provider="dev", embedding_model="dev-embedding",
                               embedding_base_url="", embedding_api_key="", rerank_provider="none",
                               rerank_model="none", rerank_base_url="", rerank_api_key="",
                               llm_connection_id=None, embedding_connection_id=None, rerank_connection_id=None,
                               max_daily_model_cost=0)
            else:
                # Real evaluation uses the existing production retry/circuit
                # policy even though this CLI disables debug SQL logging.
                runtime["provider_resilience_enabled"] = True
                runtime["max_daily_model_cost"] = daily_limit_for_cumulative_budget(
                    args.max_cost_usd, await ledger_cost(db), await ledger_cost(db, shanghai_budget_date()),
                    current_limit=runtime.get("max_daily_model_cost"),
                )
            actual_vector_type = await db.scalar(text(
                "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                "WHERE attrelid='chunks'::regclass AND attname='embedding' AND NOT attisdropped"
            ))
            if actual_vector_type != f"vector({runtime['embedding_dim']})":
                raise HarnessError("embedding_dimension_does_not_match_test_schema")
            if args.mode == "real" and args.judge_mode == "same-model":
                # Process-local opt-in: use the exact selected candidate route,
                # keep strict score parsing, and never claim an independent Judge.
                candidate_price = resolve_runtime_pricing(
                    runtime, runtime["llm_provider"], runtime["llm_model"], "eval_generation"
                )
                if candidate_price["billing_mode"] != "per_token":
                    raise HarnessError("same_model_judge_requires_per_token_pricing")
                for key in ("provider", "base_url", "api_key", "model"):
                    setattr(settings, f"eval_judge_{key}", runtime[f"llm_{key}"])
                settings.eval_judge_input_cost_per_million = float(candidate_price["input_price"])
                settings.eval_judge_output_cost_per_million = float(candidate_price["output_price"])
                # This CLI's explicit same-model mode owns its process-local
                # Judge route; an ambient independent connection must not win.
                settings.eval_judge_connection_id = ""
            runtime = await attach_judge_runtime(db, runtime)
            judge = _judge_runtime(runtime, strict=args.mode == "real")
            if args.mode == "real":
                validate_real_runtime(runtime, judge, groups=args.group_names,
                                      independent_judge=args.judge_mode == "independent")
                for capability in real_capabilities(args.group_names):
                    provider = runtime[f"{capability}_provider"]
                    pricing = resolve_runtime_pricing(runtime, provider, runtime[f"{capability}_model"],
                                                      "eval_generation" if capability == "llm" else capability)
                    validate_real_pricing(pricing, provider, capability)
                pricing = resolve_runtime_pricing(judge, judge["llm_provider"], judge["llm_model"], "eval_metric")
                validate_real_pricing(pricing, judge["llm_provider"], "judge")
            await db.commit()
            check_frozen_run(args, dataset, runtime)
            report["runtime"] = {key: runtime.get(key) for key in SAFE_RUNTIME_KEYS}
            report["judge"] = {key: judge.get(key) for key in (
                "llm_provider", "llm_model", "llm_pricing_mode", "llm_input_cost_per_million", "llm_output_cost_per_million")}
            report["judging_policy"] = {
                "mode": args.judge_mode,
                "independent": args.mode == "real" and args.judge_mode == "independent",
                "limitation": ("Candidate also scores answers; scores are not independent quality validation."
                               if args.judge_mode == "same-model" else None),
            }
            report["provider_endpoints"] = {
                "llm": runtime.get("llm_base_url"), "embedding": runtime.get("embedding_base_url"),
                "judge": judge.get("llm_base_url"),
            }
            from app.providers.registry import STRUCTURED_LLM_PURPOSES, structured_thinking_type
            report["inference_policy"] = {
                "candidate_generation_thinking": "provider_default",
                "candidate_auxiliary_thinking": {
                    purpose: structured_thinking_type(runtime["llm_model"], purpose) or "provider_default"
                    for purpose in sorted(STRUCTURED_LLM_PURPOSES)
                },
                "judge_thinking": structured_thinking_type(judge["llm_model"], "eval_metric") or "provider_default",
            }
            if args.llm_min_interval_seconds:
                from app.evaluation.provider_pacing import EvaluationRequestPacer
                from app.providers.openai_compatible import use_llm_http_hooks
                if any(config.get("llm_provider") != "openai" for config in (runtime, judge)):
                    raise HarnessError("llm_pacing_requires_openai_compatible_candidate_and_judge")
                routes: dict[str, set[str]] = {}
                for config in (runtime, judge):
                    url = config["llm_base_url"].rstrip("/") + "/chat/completions"
                    routes.setdefault(url, set()).add(config["llm_model"])
                pacer = EvaluationRequestPacer(
                    routes, interval_seconds=args.llm_min_interval_seconds,
                    cooldown_seconds=args.llm_429_cooldown_seconds,
                    secrets=tuple(str(config.get("llm_api_key") or "") for config in (runtime, judge)),
                )
                request_hooks.enter_context(use_llm_http_hooks(pacer.hooks()))
            report["request_pacing"] = {
                "enabled": pacer is not None,
                "min_interval_seconds": args.llm_min_interval_seconds,
                "http_429_cooldown_seconds": args.llm_429_cooldown_seconds,
                "scope": "compatible LLM HTTP attempts: candidate, verifier, Judge and retries; one process",
                "quota_window_verified": False,
                "timings_include_intentional_pacing": pacer is not None,
                "stop_after_consecutive_failures": args.stop_after_consecutive_failures,
            }
            report["effective_groups"] = {name: {"retrieval_mode": GROUPS[name]["retrieval_mode"],
                **{key: group_runtime(runtime, name).get(key) for key in SAFE_RUNTIME_KEYS}}
                for name in args.group_names}
            ledger_before = await ledger_cost(db)
            report["ledger_cost_before_run_usd"] = ledger_before
            fixture = await prepare_fixture(db, dataset, args, runtime, output, target)
            report["fixture"] = {key: value for key, value in fixture.items() if key != "chunks"}
            report["fixture"]["chunk_count"] = len(fixture["chunks"])
            # Resolve every selected anchor before launching generation or Judge calls.
            for case in selected_cases(dataset, args):
                resolve_case_anchors(case, fixture["chunks"])
            report["ingestion_ledger_cost_usd"] = max(0.0, await ledger_cost(db) - ledger_before)
            consecutive_failures = args.initial_consecutive_failures
            stop_reason = ("consecutive_failure_limit" if args.stop_after_consecutive_failures
                           and consecutive_failures >= args.stop_after_consecutive_failures else None)
            for repeat in range(1, args.repeats + 1):
                for case in selected_cases(dataset, args):
                    for group in args.group_names:
                        spent = await ledger_cost(db)
                        await db.commit()
                        if args.mode == "real" and spent + args.case_cost_reserve_usd > args.max_cost_usd:
                            stop_reason = "run_budget_exhausted"
                        if stop_reason:
                            report["stop_reason"] = stop_reason
                            rows.append({"case_id": case["case_id"], "category": case["category"],
                                         "group": group, "repeat": repeat, "status": "not_run",
                                         "reason": stop_reason, "metrics": {},
                                         "expected_refusal": case["expected_outcome"] == "refusal"})
                            continue
                        check_frozen_run(args, dataset, runtime)
                        report["active_case"] = {
                            "case_id": case["case_id"], "category": case["category"], "split": args.split,
                            "group": group, "repeat": repeat, "status": "attempting",
                            "expected_refusal": case["expected_outcome"] == "refusal",
                            "started_at": datetime.now(timezone.utc).isoformat(),
                        }
                        write_json(output / "results.partial.json", report)
                        first_request = len(pacer.records) if pacer else 0
                        wait_before = pacer.wait_ms if pacer else 0
                        try:
                            row = await evaluate_one(db, case=case, group=group, repeat=repeat, fixture=fixture,
                                                     dataset=dataset, runtime=group_runtime(runtime, group), args=args)
                        except CaseInterrupted as exc:
                            if pacer:
                                exc.result.update(llm_pacing_wait_ms=pacer.wait_ms - wait_before,
                                                  llm_http_attempts=pacer.records[first_request:])
                            raise
                        if pacer:
                            row.update(llm_pacing_wait_ms=pacer.wait_ms - wait_before,
                                       llm_http_attempts=pacer.records[first_request:])
                        consecutive_failures, stop_reason = stop_after_case(row, consecutive_failures, args)
                        report["final_consecutive_failures"] = consecutive_failures
                        if stop_reason:
                            report["stop_reason"] = stop_reason
                        await record_case_result(db, report, row, spent, output)
                        print(json.dumps({"progress": len(rows), "planned": plan["planned_executions"],
                                          "case_id": row["case_id"], "group": group, "status": row["status"]}), flush=True)
            report["total_ledger_cost_usd"] = await ledger_cost(db)
            report["current_run_ledger_cost_usd"] = max(0.0, report["total_ledger_cost_usd"] - ledger_before)
    except BaseException as exc:
        if isinstance(exc, CaseInterrupted):
            rows.append(exc.result)
            report.pop("active_case", None)
        report["fatal_error_type"] = type(exc).__name__
        if isinstance(exc, HarnessError):
            report["fatal_error_code"] = str(exc)
        report["total_ledger_cost_usd"] = None
        report["cost_finalization"] = "interrupted; inspect dedicated database ledger before resuming"
        completed_keys = {(row["case_id"], row["group"], row["repeat"]) for row in rows}
        for repeat in range(1, args.repeats + 1):
            for case in selected_cases(dataset, args):
                for group in args.group_names:
                    if (case["case_id"], group, repeat) not in completed_keys:
                        rows.append({"case_id": case["case_id"], "category": case["category"],
                                     "group": group, "repeat": repeat, "status": "not_run",
                                     "reason": "run_aborted", "metrics": {},
                                     "expected_refusal": case["expected_outcome"] == "refusal"})
        finalize_report(report, args)
        write_json(output / "report.json", report)
        raise
    finally:
        request_hooks.close()
        await engine.dispose()
    finalize_report(report, args)
    return report


def configure_isolated_environment(args, output: Path) -> None:
    # Only run calls this, before any app.config import. A fresh child directory
    # and its fresh parent cannot contain the two default dotenv locations.
    if "app.config" in sys.modules:
        raise HarnessError("run_requires_fresh_process_before_app_config_import")
    isolated_parent = Path(tempfile.mkdtemp(prefix="config-isolation-", dir=output))
    isolated_cwd = isolated_parent / "cwd"
    isolated_cwd.mkdir()
    os.chdir(isolated_cwd)
    os.environ["DATABASE_URL"] = args.test_database_url
    os.environ["UPLOAD_DIR"] = str(output / "uploads")
    os.environ["ENVIRONMENT"] = "development"
    os.environ["DEBUG"] = "true"
    os.environ["ENABLE_AGENTIC"] = "false"
    os.environ["ENABLE_GRAPHRAG"] = "false"
    os.environ["GRAPH_AUTO_BUILD"] = "false"
    os.environ["ENABLE_LLM_CONTEXTUALIZER"] = "false"
    if args.mode == "dev":
        for capability in ("LLM", "EMBEDDING"):
            os.environ[f"{capability}_PROVIDER"] = "dev"
            os.environ[f"{capability}_MODEL"] = "dev-llm" if capability == "LLM" else "dev-embedding"
            os.environ[f"{capability}_API_KEY"] = ""
        os.environ["RERANK_PROVIDER"] = "none"
        for name in ("EVAL_JUDGE_PROVIDER", "EVAL_JUDGE_MODEL", "EVAL_JUDGE_BASE_URL", "EVAL_JUDGE_API_KEY", "EVAL_JUDGE_CONNECTION_ID"):
            os.environ[name] = ""
        os.environ["MAX_DAILY_MODEL_COST"] = "0"
    else:
        os.environ["MAX_DAILY_MODEL_COST"] = str(args.max_cost_usd)
        os.environ["EVAL_MAX_COST_USD"] = str(args.max_cost_usd)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("inspect", "validate", "run"))
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument("--mode", choices=("dev", "real"), default="dev")
    parser.add_argument("--judge-mode", choices=("independent", "same-model"), default="independent",
                        help="Same-model scoring is explicit and is not independent quality evidence.")
    parser.add_argument("--split", choices=("dev", "holdout"), default="dev")
    parser.add_argument("--groups", default=DEFAULT_GROUPS)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--max-cases", type=int)
    parser.add_argument("--case-ids", help="Comma-separated case IDs for a focused replay within the selected split.")
    parser.add_argument("--test-database-url", default="")
    parser.add_argument("--confirm-new-test-db", default="")
    parser.add_argument("--reuse-fixture")
    parser.add_argument("--allow-real-providers", action="store_true")
    parser.add_argument("--max-cost-usd", type=float, default=0)
    parser.add_argument("--case-cost-reserve-usd", type=float, default=0)
    parser.add_argument("--ingestion-cost-reserve-usd", type=float, default=0)
    parser.add_argument("--case-timeout", type=float, default=300)
    parser.add_argument("--llm-min-interval-seconds", type=float, default=0,
                        help="Opt-in per-process interval for compatible chat HTTP attempts; included in timing.")
    parser.add_argument("--llm-429-cooldown-seconds", type=float, default=60)
    parser.add_argument("--stop-after-consecutive-failures", type=int, default=0,
                        help="Stop the batch after this many failed cases; zero disables early stopping.")
    parser.add_argument("--failure-policy", choices=("all", "execution"), default="all",
                        help="Execution policy retains quality failures but only counts execution/Judge faults toward early stop.")
    parser.add_argument("--initial-consecutive-failures", type=int, default=0,
                        help="Carry the same study's failure streak across admitted batches/day boundaries.")
    parser.add_argument("--freeze-file", help="Immutable study identity checked before every paid case.")
    parser.add_argument("--output-dir", default=str(ROOT / ".runtime/resume-eval" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")))
    args = parser.parse_args(argv)
    args.group_names = list(dict.fromkeys(args.groups.split(",")))
    if not args.group_names or any(name not in GROUPS for name in args.group_names):
        parser.error("unknown ablation group")
    args.dataset = str(Path(args.dataset).resolve())
    if args.reuse_fixture:
        args.reuse_fixture = str(Path(args.reuse_fixture).resolve())
    if args.freeze_file:
        args.freeze_file = str(Path(args.freeze_file).resolve())
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        dataset = load_resume_dataset(args.dataset)
        if args.command != "run":
            print(json.dumps(dataset.inspect() if args.command == "inspect" else dataset.validation,
                             ensure_ascii=False, indent=2))
            return 0
        target = validate_run_arguments(args)
        check_frozen_run(args, dataset)
        plan = plan_run(dataset, args)
        output = protected_output(Path(args.output_dir))
        output.mkdir(parents=True, exist_ok=False)
        revision = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                  capture_output=True, text=True).stdout.strip()
        write_json(output / "plan.json", {"target": target, "plan": plan,
                                          "dataset_hash": dataset.manifest["dataset_sha256"],
                                          "revision": revision, "mode": args.mode})
        configure_isolated_environment(args, output)
        report = asyncio.run(execute_run(dataset, args, output, target, plan))
        report["revision"] = revision
        write_json(output / "report.json", report)
        partial_path = output / "results.partial.json"
        if partial_path.exists():
            partial_path.unlink()
        print(json.dumps({"output": str(output / "report.json"), "groups": report["groups"]}, ensure_ascii=False))
        outcome_key = "execution_status" if args.failure_policy == "execution" else "status"
        return int(any(row.get(outcome_key, row["status"]) != "completed" for row in report["results"]))
    except Exception as exc:
        # Provider/SQL exceptions may embed credentials; expose stable codes only.
        message = str(exc) if isinstance(exc, (HarnessError, ResumeDatasetError)) else type(exc).__name__
        print(f"resume_evaluation_failed:{message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
