"""评测服务。"""
import asyncio
import logging
import math
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from functools import partial
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.evaluation.anchors import (
    LEGACY_CHUNKS_NOT_SERVED,
    ServedChunk,
    document_anchors,
    resolve_anchors,
)
from app.evaluation.provenance import (
    compare_metrics,
    dataset_identity,
    evaluate_gate,
    model_family,
    percentile,
    prompt_manifest,
    safe_runtime_snapshot,
    sha256,
    tool_schema_identity,
)
from app.evaluation.scoring_deadline import (
    SCORING_BUDGET_ERROR_CODE,
    get_scoring_deadline,
    plan_judge_calls,
)
from app.ingestion.tokenizer import estimate_tokens
from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.models.eval import EvalQuestion, EvalRun
from app.observability.budget import (
    ModelBudgetExceededError,
    ModelPricingConfigurationError,
    resolve_runtime_pricing,
)
from app.observability.cost import estimate_cost
from app.observability.execution_meter import use_execution_meter
from app.rag.eval_metrics import (
    METRIC_CONTRACT_VERSION,
    answer_assessment,
    answer_relevancy,
    citation_accuracy,
    citation_coverage,
    citation_support_accuracy,
    context_precision,
    faithfulness,
    factual_claims,
    metric_observations,
    split_claims,
)
from app.rag.generator import align_citations
from app.rag.execution import RagCompleted, RagDelta, RagExecutionEngine, RagExecutionRequest
from app.rag.prompt import build_context_block
from app.retrieval.applicability import applicable_condition, business_today, use_business_date
from app.retrieval.pipeline import retrieve
from app.retrieval.vector_search import served_version_condition
from app.services.settings_service import get_effective_settings

logger = logging.getLogger(__name__)


class EvalJudgeConfigurationError(RuntimeError):
    """Judge 环境变量缺失/不完整。strict 运行必须失败;交互式运行降级自评。"""


_SCORING_ERROR_CODES = frozenset({
    "eval_judge_invalid_response", "eval_judge_unavailable", SCORING_BUDGET_ERROR_CODE,
})
_SCORING_METRIC_KEYS = (
    "faithfulness", "answer_relevancy", "context_precision",
    "expected_chunk_citation_accuracy", "citation_accuracy", "citation_coverage",
    "answer_correctness", "semantic_refusal",
)


class EvalScoringError(RuntimeError):
    """An unsuccessful Judge operation carrying only evidence already computed."""

    def __init__(self, code: str, *, metrics: dict, details: list[dict]):
        self.code = code if isinstance(code, str) and code in _SCORING_ERROR_CODES else "eval_scoring_failed"
        super().__init__(self.code)
        self.metrics = dict(metrics)
        self.details = [dict(detail) for detail in details]


class EvalMetricIncompleteError(RuntimeError):
    """Keep computed evidence while the strict quality gate remains failed.

    These attributes are an internal handoff to the offline harness, not an
    alternative successful EvalRun or an HTTP response payload.
    """

    def __init__(self, *, metrics: dict, details: list[dict], incomplete: list[dict]):
        super().__init__("eval_metric_incomplete")
        self.metrics = dict(metrics)
        self.details = [dict(detail) for detail in details]
        self.incomplete = incomplete
        self.quality_only = bool(incomplete) and all(
            row["unscored_reasons"]
            and all(reason in {"no_valid_citations", "no_retrieved_context"}
                    for reason in row["unscored_reasons"].values())
            for row in incomplete
        )


def _expected_set(question: EvalQuestion) -> set[str]:
    return {str(item) for item in question.expected_chunk_ids or []}


def _evidence_groups(question: EvalQuestion, overrides: dict | None) -> list[set[str]] | None:
    """Optional internal anchor groups; each group contains interchangeable chunks."""
    if overrides is None:
        return None
    key = str(question.case_id or question.id)
    if key not in overrides:
        raise ValueError("eval_evidence_groups_missing_case")
    raw = overrides[key]
    if not isinstance(raw, list) or any(
        not isinstance(group, list) or not group
        or any(not isinstance(item, str) or not item for item in group)
        for group in raw
    ):
        raise ValueError("eval_evidence_groups_invalid")
    return [set(group) for group in raw]


def compute_retrieval_rank_metrics(
    retrieved_ids: list[str],
    expected_groups: list[set[str]],
    *,
    k: int = 10,
) -> dict[str, float]:
    """按锚点等价组计算标准 Recall@K、MRR@K 与二值 nDCG@K（供离线对照脚本复用）。"""
    top = retrieved_ids[:k]
    if not expected_groups:
        return {"recall_at_k": 0.0, "mrr_at_k": 0.0, "ndcg_at_k": 0.0}
    first_ranks = [
        next((rank for rank, cid in enumerate(top, start=1) if cid in group), None)
        for group in expected_groups
    ]
    recall = sum(rank is not None for rank in first_ranks) / len(expected_groups)
    all_gold = set().union(*expected_groups)
    first_any = next((rank for rank, cid in enumerate(top, start=1) if cid in all_gold), None)
    mrr = 1.0 / first_any if first_any is not None else 0.0
    # 同一 chunk 可能覆盖多个锚点，二值 nDCG 按去重后的命中排名计算，确保严格 ∈ [0, 1]。
    unique_hit_ranks = sorted({rank for rank in first_ranks if rank is not None})
    # 计算覆盖全部锚点组所需的最小不重复 chunk 数作为理想集合上界。
    remaining = list(expected_groups)
    min_ideal_chunks = 0
    while remaining:
        counts: Counter[str] = Counter()
        for group in remaining:
            for cid in group:
                counts[cid] += 1
        best_cid, _ = counts.most_common(1)[0]
        remaining = [group for group in remaining if best_cid not in group]
        min_ideal_chunks += 1
    dcg = sum(1.0 / math.log2(rank + 1) for rank in unique_hit_ranks)
    ideal_count = min(max(min_ideal_chunks, len(unique_hit_ranks)), k)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_count + 1))
    return {
        "recall_at_k": recall,
        "mrr_at_k": mrr,
        "ndcg_at_k": min(1.0, dcg / idcg) if idcg > 0 else 0.0,
    }


def _evidence_coverage(retrieved_ids: list[str], groups: list[set[str]]) -> dict:
    """Coverage and mean first-hit discount; this is explicitly not passage nDCG."""
    first_ranks = [next((rank for rank, chunk_id in enumerate(retrieved_ids, 1)
                         if chunk_id in group), None) for group in groups]
    matched = sum(rank is not None for rank in first_ranks)
    return {
        "expected_anchor_count": len(groups), "matched_anchor_count": matched,
        "anchor_first_hit_ranks": first_ranks,
        "recall_at_k": matched / len(groups) if groups else None,
        "evidence_discounted_coverage_at_k": (
            sum(1 / math.log2(rank + 1) for rank in first_ranks if rank is not None) / len(groups)
            if groups else None
        ),
    }


@dataclass(frozen=True)
class _ServedSnapshot:
    """The document versions a run serves, and their chunks (W-05).

    ``sha256`` identifies the served knowledge by each document's normalized
    text, not its version id: re-indexing mints a new version with the same
    text, and that run must stay comparable as quality.
    """

    versions: list[dict[str, Any]]
    sha256: str
    chunk_ids: frozenset[str]
    chunks: list[ServedChunk] | None


async def _load_served_snapshot(
    db: AsyncSession,
    kb_id: uuid.UUID,
    preview_version_ids: list[uuid.UUID],
    *,
    with_content: bool,
) -> _ServedSnapshot | None:
    """Record exactly what retrieval serves on the run's business date.

    A previewed version stands in for its document's current version, as in
    :func:`served_version_condition`. Chunk text is read only when a question
    has document anchors to resolve.
    """

    if not isinstance(db, AsyncSession):
        return None
    version_columns = (DocumentVersion.id, DocumentVersion.version_no, DocumentVersion.normalized_text_hash)
    current = (
        select(Document.id, *version_columns)
        .join(DocumentVersion, DocumentVersion.id == Document.current_version_id)
        .where(Document.knowledge_base_id == kb_id, applicable_condition())
    )
    from app.retrieval.snapshot_scope import current_snapshot_versions
    fixed_versions = current_snapshot_versions()
    if fixed_versions is not None:
        current = (select(Document.id, *version_columns)
            .join(DocumentVersion, DocumentVersion.document_id == Document.id)
            .where(Document.knowledge_base_id == kb_id, DocumentVersion.id.in_(fixed_versions)))
    rows = list((await db.execute(current)).all())
    if preview_version_ids:
        previewed = list((await db.execute(
            select(DocumentVersion.document_id, *version_columns)
            .join(Document, Document.id == DocumentVersion.document_id)
            .where(Document.knowledge_base_id == kb_id, DocumentVersion.id.in_(preview_version_ids))
        )).all())
        replaced = {row[0] for row in previewed}
        rows = [row for row in rows if row[0] not in replaced] + previewed
    versions = sorted(
        ({"document_id": str(document_id), "version_id": str(version_id), "version_no": int(version_no),
          "text_sha256": text_hash}
         for document_id, version_id, version_no, text_hash in rows),
        key=lambda item: item["document_id"],
    )
    # A version without a text hash falls back to its own id.
    knowledge = [
        {"document_id": item["document_id"], "text": item["text_sha256"] or f"version:{item['version_id']}"}
        for item in versions
    ]
    columns = [Chunk.id, Chunk.document_id, Chunk.document_version_id, Chunk.seq, Chunk.heading_path]
    served = (
        select(*columns, *([Chunk.content] if with_content else []))
        .join(Document, Document.id == Chunk.document_id)
        .where(Chunk.knowledge_base_id == kb_id, served_version_condition(preview_version_ids or None))
    )
    chunk_rows = list((await db.execute(served)).all())
    chunks = [
        ServedChunk(id=str(row[0]), document_id=str(row[1]), version_id=str(row[2]),
                    seq=int(row[3]), heading_path=str(row[4] or ""), content=str(row[5]))
        for row in chunk_rows
    ] if with_content else None
    return _ServedSnapshot(
        versions=versions,
        sha256=sha256(knowledge),
        chunk_ids=frozenset(str(row[0]) for row in chunk_rows),
        chunks=chunks,
    )


@dataclass(frozen=True)
class _QuestionEvidence:
    groups: list[set[str]] | None
    expected: set[str]
    source: str
    unscorable_reason: str | None = None
    anchor_mapping: list[dict] | None = None


def _question_evidence(
    question: EvalQuestion,
    overrides: dict | None,
    snapshot: _ServedSnapshot | None,
) -> _QuestionEvidence:
    """Gold evidence in priority order: harness groups, document anchors
    resolved against the served chunks, then legacy chunk ids. Evidence that
    no longer exists makes the question unscorable instead of a miss."""

    groups = _evidence_groups(question, overrides)
    if groups is not None:
        return _QuestionEvidence(groups, set().union(*groups), "harness_groups")
    anchors = document_anchors(question.evidence_anchors)
    if anchors and snapshot is not None and snapshot.chunks is not None:
        resolution = resolve_anchors(anchors, snapshot.chunks)
        if resolution.unscorable_reason is not None:
            return _QuestionEvidence(None, set(), "document_anchors",
                                     resolution.unscorable_reason, resolution.mapping)
        return _QuestionEvidence(resolution.groups, set().union(*resolution.groups),
                                 "document_anchors", anchor_mapping=resolution.mapping)
    expected = _expected_set(question)
    if expected and snapshot is not None and not expected <= snapshot.chunk_ids:
        return _QuestionEvidence(None, set(), "chunk_ids", LEGACY_CHUNKS_NOT_SERVED)
    return _QuestionEvidence(None, expected, "chunk_ids" if expected else "unannotated")


def _candidate_trace(candidate) -> dict:
    neighbor_of = getattr(candidate, "neighbor_of", None)
    return {
        "chunk_id": str(candidate.chunk_id),
        "document_id": str(candidate.document_id),
        "score": candidate.score,
        "heading_path": candidate.heading_path,
        "page_from": candidate.page_from,
        "page_to": candidate.page_to,
        "neighbor_of": str(neighbor_of) if neighbor_of is not None else None,
    }


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


async def attach_judge_runtime(db: AsyncSession, runtime_settings: dict[str, Any]) -> dict[str, Any]:
    """Resolve an explicitly selected Judge through the normal connection vault."""
    identity = settings.eval_judge_connection_id.strip()
    if not identity:
        return runtime_settings
    from app.services.provider_connection_service import require_ready_provider_connection, resolve_connection_runtime
    from app.services.model_price_service import attach_approved_quote, get_approved_quote

    model = settings.eval_judge_model.strip()
    if not model:
        raise EvalJudgeConfigurationError("eval_judge_incomplete")
    connection = await require_ready_provider_connection(db, uuid.UUID(identity), "llm")
    route = {**resolve_connection_runtime(connection, "llm"), "llm_model": model,
             "llm_pricing_mode": "catalog", "llm_fallback": None, "llm_fallbacks": None}
    quote = await get_approved_quote(db, identity, model, "llm")
    if quote is None:
        raise EvalJudgeConfigurationError("eval_judge_pricing_not_configured")
    await attach_approved_quote(db, route, connection_id=identity, model=model, capability="llm")
    return {**runtime_settings, "eval_judge_runtime": route}


def _judge_runtime(runtime_settings: dict[str, Any], *, strict: bool) -> dict[str, Any]:
    """Build an isolated Judge route without persisting its credential."""
    retry = {
        "eval_metric_max_output_tokens": settings.eval_judge_max_output_tokens,
        "provider_resilience_enabled": True,
        "provider_retry_attempts": settings.eval_judge_retry_attempts,
        "provider_retry_base_seconds": settings.eval_judge_retry_base_seconds,
        "provider_retry_max_seconds": settings.eval_judge_retry_max_seconds,
        "provider_retry_after_max_seconds": 120.0,
    }
    route = runtime_settings.get("eval_judge_runtime")
    if route is not None:
        if not isinstance(route, dict) or not all(route.get(key) for key in (
            "llm_provider", "llm_model", "llm_connection_id"
        )) or not route.get("approved_price_quotes"):
            raise EvalJudgeConfigurationError("eval_judge_incomplete")
        return {**runtime_settings, **route, **retry, "llm_fallback": None, "llm_fallbacks": None}
    if settings.eval_judge_connection_id.strip():
        # Synchronous callers must not silently use a legacy env route when
        # a database Judge was selected but not resolved by their entry point.
        raise EvalJudgeConfigurationError("eval_judge_connection_unresolved")
    configured = {
        "llm_provider": settings.eval_judge_provider.strip(),
        "llm_base_url": settings.eval_judge_base_url.strip(),
        "llm_api_key": settings.eval_judge_api_key,
        "llm_model": settings.eval_judge_model.strip(),
    }
    has_any = any(configured.values())
    if not has_any:
        if strict:
            raise EvalJudgeConfigurationError("eval_judge_not_configured")
        return runtime_settings
    if not all(configured.values()):
        if strict:
            raise EvalJudgeConfigurationError("eval_judge_incomplete")
        # 部分配置(如 key 还在开通中)不应让交互式评估 500;降级为候选模型
        # 自评,与"未配置 judge"的非 strict 语义一致。
        missing = sorted(key for key, value in configured.items() if not value)
        logger.warning(
            "eval judge env partially configured (missing: %s); interactive run falls back to the candidate model",
            ", ".join(missing),
        )
        return runtime_settings
    if strict and (
        settings.eval_judge_input_cost_per_million <= 0
        and settings.eval_judge_output_cost_per_million <= 0
    ):
        raise EvalJudgeConfigurationError("eval_judge_pricing_not_configured")
    return {
        **runtime_settings,
        **configured,
        "llm_pricing_mode": "custom",
        "llm_input_cost_per_million": settings.eval_judge_input_cost_per_million,
        "llm_output_cost_per_million": settings.eval_judge_output_cost_per_million,
        "provider_connection_id": None,
        "llm_connection_id": None,
        "llm_fallback": None,
        "llm_fallbacks": None,
        **retry,
    }


def independent_judge_runtime(runtime_settings: dict[str, Any]) -> dict[str, Any]:
    """The offline evaluation judge route, required and priced (strict).

    Raises ``EvalJudgeConfigurationError`` when the judge is missing, partly
    configured or unpriced. Online quality sampling (Q-12) uses the same judge.
    """

    return _judge_runtime(runtime_settings, strict=True)


def _legacy_metrics(run: EvalRun) -> dict[str, Any]:
    metrics = dict(run.metrics) if isinstance(getattr(run, "metrics", None), dict) else {}
    detail = getattr(run, "detail", None)
    aggregate = detail.get("aggregate") if isinstance(detail, dict) else None
    if isinstance(aggregate, dict):
        for key, value in aggregate.items():
            metrics.setdefault(key, value)
    for key in (
        "recall_at_k", "hit_at_k", "ndcg_at_k", "mrr", "citation_accuracy",
        "faithfulness", "total_cost", "answer_correctness", "tool_selection_accuracy",
        "approval_safety_rate", "p50_latency_ms", "p95_latency_ms", "p99_latency_ms",
    ):
        if hasattr(run, key):
            metrics.setdefault(key, getattr(run, key))
    return metrics


async def _previous_run(
    db: AsyncSession,
    *,
    kb_id: uuid.UUID,
    suite_name: str,
    dataset_hash: str,
    pinned_business_date: date | None = None,
    served_versions_sha256: str | None = None,
) -> tuple[EvalRun | None, bool]:
    """The latest comparable completed run, and whether its knowledge differs.

    A run pinned to a business date compares only with runs pinned to the
    same date; an unpinned run (judged on its own today) only with other
    unpinned runs. Pre-publish (preview) runs are never a baseline. A run
    serving the same document versions is preferred; otherwise the latest
    run is returned with ``knowledge_changed`` so its deltas are read as a
    content change, not a quality regression (W-05).
    """

    if not isinstance(db, AsyncSession):
        return None, False
    pinned = EvalRun.config["business_date_pinned"].as_boolean()
    if pinned_business_date is not None:
        applicability_filter = and_(
            pinned.is_(True),
            EvalRun.config["business_date"].as_string() == pinned_business_date.isoformat(),
        )
    else:
        applicability_filter = pinned.isnot(True)
    comparable = select(EvalRun).where(
        EvalRun.knowledge_base_id == kb_id,
        EvalRun.suite_name == suite_name,
        EvalRun.dataset_hash == dataset_hash,
        EvalRun.status == "completed",
        applicability_filter,
        EvalRun.config["preview"].as_boolean().isnot(True),
    ).order_by(EvalRun.created_at.desc()).limit(1)
    if served_versions_sha256 is None:
        return await db.scalar(comparable), False
    same_knowledge = await db.scalar(comparable.where(
        EvalRun.config["served_versions_sha256"].as_string() == served_versions_sha256
    ))
    if same_knowledge is not None:
        return same_knowledge, False
    latest = await db.scalar(comparable)
    return latest, latest is not None


@dataclass
class _EvalAccumulators:
    """finding-05: carry the per-case accumulators out of the main loop so the
    final aggregation + persistence step can be its own function instead of
    living inside run_eval's body."""

    details: list[dict] = field(default_factory=list)
    total_latency: int = 0
    scored: int = 0
    hits: int = 0
    recall_sum: float = 0.0
    ndcg_sum: float = 0.0
    reciprocal_rank_sum: float = 0.0
    faith_vals: list[float] = field(default_factory=list)
    citation_vals: list[float] = field(default_factory=list)
    citation_coverage_vals: list[float] = field(default_factory=list)
    relevancy_vals: list[float] = field(default_factory=list)
    precision_vals: list[float] = field(default_factory=list)
    total_cost: float = 0.0
    engine_cost_total: float = 0.0
    total_token_in: int = 0
    total_token_out: int = 0
    first_token_latencies: list[int] = field(default_factory=list)
    answer_correctness_vals: list[float] = field(default_factory=list)
    expected_refusals: int = 0
    predicted_refusals: int = 0
    correctly_refused: int = 0
    case_latencies: list[int] = field(default_factory=list)


def _build_eval_run(
    *,
    kb_id: uuid.UUID,
    effective_top_k: int,
    runtime_settings: dict[str, Any],
    recall: float | None,
    hit_at_k: float | None,
    ndcg: float | None,
    mrr: float | None,
    citation_accuracy_score: float | None,
    faithfulness_score: float | None,
    avg_latency: int,
    measured_cost: float | None,
    total_cost: float,
    details: list[dict],
    questions: list[EvalQuestion],
    scored: int,
    run_generation: bool,
    aggregate: dict[str, Any] | None,
    identity: dict[str, str],
    judge_settings: dict[str, Any] | None,
    candidate_provider: str,
    candidate_model: str,
    metrics: dict[str, Any],
    comparison: dict[str, Any],
    gate: dict[str, Any],
    previous: EvalRun | None,
    eval_started_at: datetime,
    answer_prompt_override: dict[str, str] | None = None,
    business_date: date | None = None,
    business_date_pinned: bool = False,
    served: _ServedSnapshot | None = None,
    preview_version_ids: list[uuid.UUID] | None = None,
    scoring_coverage: dict[str, Any] | None = None,
    baseline_provenance: dict[str, Any] | None = None,
) -> EvalRun:
    """finding-05 extraction: build the EvalRun ORM object.

    Keeps run_eval's tail focused on persistence (add/commit/refresh)
    rather than field-by-field ORM construction.
    """
    prompts = prompt_manifest()
    if answer_prompt_override is not None:
        prompts = [
            dict(answer_prompt_override) if item["prompt_id"] == "rag_answer" else item
            for item in prompts
        ]
    return EvalRun(
        knowledge_base_id=kb_id,
        config={
            "top_k": effective_top_k,
            "max_generation_context_chunks": runtime_settings["max_generation_context_chunks"],
            "vector_top_k": int(runtime_settings["vector_top_k"]),
            "keyword_top_k": int(runtime_settings["keyword_top_k"]),
            "rrf_k": int(runtime_settings["rrf_k"]),
            "rerank_provider": runtime_settings.get("rerank_provider", settings.rerank_provider),
            "parser_profile": runtime_settings.get("parser_profile", settings.parser_profile),
            "vision_provider": runtime_settings.get("vision_provider", settings.vision_provider),
            "ocr_provider": runtime_settings.get("ocr_provider", settings.ocr_provider),
            # I-07: the day document applicability was judged on.
            "business_date": business_date.isoformat() if business_date else None,
            # Only a pinned run is compared with runs pinned to the same day.
            "business_date_pinned": business_date_pinned,
            # W-05: the knowledge this run served. Runs are compared as
            # quality only when these hashes match.
            "served_versions": served.versions if served is not None else None,
            "served_versions_sha256": served.sha256 if served is not None else None,
            # A pre-publish run serves pending versions and is never a baseline.
            "preview": bool(preview_version_ids),
            "preview_version_ids": [str(item) for item in preview_version_ids or []],
        },
        recall_at_k=recall,
        hit_at_k=hit_at_k,
        ndcg_at_k=ndcg,
        mrr=mrr,
        citation_accuracy=citation_accuracy_score,
        faithfulness=faithfulness_score,
        avg_latency_ms=avg_latency,
        total_cost=(measured_cost if measured_cost is not None else total_cost) if run_generation else None,
        detail={
            "questions": details,
            "total": len(questions),
            "scored": scored,
            "run_generation": run_generation,
            "aggregate": aggregate,
            "scoring_coverage": scoring_coverage,
            "provenance": {
                "dataset": identity,
                "runtime": safe_runtime_snapshot(runtime_settings),
                "judge": safe_runtime_snapshot(judge_settings) if judge_settings else None,
                "baseline": baseline_provenance,
            },
        },
        status="completed",
        suite_name=identity["suite_name"],
        dataset_version=identity["dataset_version"],
        dataset_hash=identity["dataset_hash"],
        candidate_provider=candidate_provider,
        candidate_model=candidate_model,
        judge_provider=(str(judge_settings.get("llm_provider")) if judge_settings else None),
        judge_model=(str(judge_settings.get("llm_model")) if judge_settings else None),
        prompt_manifest=prompts,
        **tool_schema_identity(),
        metrics=metrics,
        comparison=comparison,
        gate=gate,
        baseline_run_id=previous.id if previous is not None else None,
        started_at=eval_started_at,
        finished_at=datetime.now(timezone.utc),
        answer_correctness=metrics["answer_correctness"],
        tool_selection_accuracy=metrics["tool_selection_accuracy"],
        approval_safety_rate=metrics["approval_safety_rate"],
        p50_latency_ms=metrics["p50_latency_ms"],
        p95_latency_ms=metrics["p95_latency_ms"],
        p99_latency_ms=metrics["p99_latency_ms"],
    )


def _validate_strict_judge_outputs(
    *,
    metrics: dict[str, Any],
    details: list[dict],
) -> None:
    """finding-05 extraction: strict-judge post-run validation.

    Enforces the CI gate: budget ceiling + every required metric present
    on every case. Runs after the per-case loop so all details are
    available.
    """
    if settings.eval_max_cost_usd <= 0:
        raise RuntimeError("eval_max_cost_not_configured")
    if metrics["total_cost"] is None:
        raise RuntimeError("eval_cost_unavailable")
    if float(metrics["total_cost"]) > settings.eval_max_cost_usd:
        raise RuntimeError("eval_max_cost_exceeded")
    incomplete = []
    for detail in details:
        required = ["answer_correctness", "answer_relevancy", "semantic_refusal"]
        if not detail.get("expected_refusal"):
            required.extend(
                ("citation_accuracy", "faithfulness", "context_precision")
            )
        missing = [name for name in required if detail.get(name) is None]
        if missing:
            reasons = {}
            for name in missing:
                if name == "citation_accuracy" and not detail.get("cited_chunk_ids"):
                    reasons[name] = "no_valid_citations"
                elif name == "context_precision" and detail.get("generation_context_count") == 0:
                    reasons[name] = "no_retrieved_context"
                else:
                    reasons[name] = "required_metric_missing"
            detail["metric_unscored_reasons"] = reasons
            incomplete.append(
                {
                    "question_id": detail.get("question_id"),
                    "missing": missing,
                    "unscored_reasons": reasons,
                }
            )
    if incomplete:
        raise EvalMetricIncompleteError(metrics=metrics, details=details, incomplete=incomplete)


def _validate_strict_judge_inputs(
    *,
    run_generation: bool,
    questions: list[EvalQuestion],
    runtime_settings: dict[str, Any],
    candidate_provider: str,
    candidate_model: str,
) -> None:
    """finding-05 extraction: strict-judge precondition checks."""
    if not run_generation:
        raise RuntimeError("eval_generation_required")
    if not questions:
        raise RuntimeError("eval_cases_missing")
    incomplete = [
        question.case_id or str(question.id)
        for question in questions
        if not question.case_id
        or not question.expected_answer
        or (question.question_type != "refusal" and not question.evidence_anchors)
    ]
    if incomplete:
        raise RuntimeError("eval_case_incomplete")
    try:
        resolve_runtime_pricing(
            runtime_settings,
            candidate_provider,
            candidate_model,
            "eval_generation",
        )
    except ModelPricingConfigurationError as exc:
        raise RuntimeError("eval_candidate_pricing_not_configured") from exc


async def run_eval(
    db: AsyncSession,
    kb_id: uuid.UUID,
    *,
    business_date: date | None = None,
    **options: Any,
) -> EvalRun:
    """Run the suite with document applicability (I-07) judged on one day.

    ``business_date`` defaults to today (Asia/Shanghai) and is recorded in the
    run's config, so a later run can pin the same day and stay comparable
    after a document's period ends. It only fixes the applicability
    judgement; versions and links are read as they are now.
    """

    day = business_date or business_today()
    with use_business_date(day):
        return await _run_eval(
            db, kb_id, business_date=day, business_date_pinned=business_date is not None, **options
        )


async def _run_eval(
    db: AsyncSession,
    kb_id: uuid.UUID,
    *,
    business_date: date,
    business_date_pinned: bool = False,
    top_k: int | None = None,
    run_generation: bool = False,
    suite_name: str = "kb-live",
    dataset_version: str | None = None,
    strict_judge: bool = False,
    baseline_metrics: dict[str, Any] | None = None,
    baseline_selection: str = "previous",
    baseline_provenance: dict[str, Any] | None = None,
    gate_skipped_relative_metrics: dict[str, str] | None = None,
    agent_metrics: dict[str, float] | None = None,
    dataset_identity_override: dict[str, str] | None = None,
    extra_cost: float = 0.0,
    runtime_settings_override: dict[str, Any] | None = None,
    rag_engine: RagExecutionEngine | None = None,
    expected_evidence_groups: dict[str, list[list[str]]] | None = None,
    allow_same_model_judge: bool = False,
    preview_version_ids: list[uuid.UUID] | None = None,
    on_case_completed: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    question_set: list[Any] | None = None,
    knowledge_changed_override: bool = False,
    quality_config: dict[str, Any] | None = None,
    platform_task_id: uuid.UUID | None = None,
) -> EvalRun:
    if baseline_selection not in {"previous", "explicit", "none"}:
        raise ValueError("invalid_baseline_selection")
    if baseline_selection == "explicit" and baseline_metrics is None:
        raise ValueError("explicit_baseline_required")
    if baseline_selection != "explicit" and baseline_metrics is not None:
        raise ValueError("baseline_metrics_require_explicit_selection")
    question_query = select(EvalQuestion).where(EvalQuestion.knowledge_base_id == kb_id)
    # The interactive ``kb-live`` view remains backwards compatible and sees
    # legacy questions. Named suites are isolated so manual UI edits cannot
    # accidentally contaminate a CI gate.
    if suite_name != "kb-live":
        question_query = question_query.where(EvalQuestion.suite_name == suite_name)
    questions = question_set if question_set is not None else list(await db.scalars(question_query.order_by(EvalQuestion.created_at.asc())))
    runtime_settings = runtime_settings_override or await get_effective_settings(db)
    if run_generation and runtime_settings.get("eval_judge_runtime") is None:
        runtime_settings = await attach_judge_runtime(db, runtime_settings)
    effective_top_k = top_k or int(runtime_settings["rerank_top_k"])
    max_gen = max(1, int(
        runtime_settings.get("max_generation_context_chunks", settings.max_generation_context_chunks) or 6
    ))
    # Candidate retrieval count and generation context count are independent.
    # The engine, Judge and persisted provenance all receive the same limit.
    runtime_settings = {**runtime_settings, "rerank_top_k": effective_top_k,
                        "max_generation_context_chunks": max_gen}
    preview_ids = list(dict.fromkeys(preview_version_ids or []))
    if preview_ids and runtime_settings.get("enable_graphrag"):
        # The entity graph is built from published versions only; in a
        # pre-publish run it would serve the chunks the preview replaces.
        runtime_settings = {**runtime_settings, "enable_graphrag": False}
    served = await _load_served_snapshot(
        db, kb_id, preview_ids,
        with_content=expected_evidence_groups is None
        and any(document_anchors(question.evidence_anchors) for question in questions),
    )
    evidence_by_question = {
        str(question.id): _question_evidence(question, expected_evidence_groups, served)
        for question in questions
    }
    unscorable = {
        key: evidence.unscorable_reason for key, evidence in evidence_by_question.items()
        if evidence.unscorable_reason is not None
    }
    unannotated = sum(
        1 for question in questions
        if evidence_by_question[str(question.id)].source == "unannotated"
        and question.question_type != "refusal"
    )
    from app.evaluation.runtime import module_runtime
    candidate_runtime = module_runtime(runtime_settings, "chat")
    candidate_provider = str(candidate_runtime.get("llm_provider") or settings.llm_provider)
    candidate_model = str(candidate_runtime.get("llm_model") or settings.llm_model)
    if strict_judge:
        _validate_strict_judge_inputs(
            run_generation=run_generation,
            questions=questions,
            runtime_settings=runtime_settings,
            candidate_provider=candidate_provider,
            candidate_model=candidate_model,
        )
        if unscorable:
            # A strict gate cannot pass on evidence it could not locate.
            raise RuntimeError("eval_anchor_unscorable")
    identity = dataset_identity(
        questions,
        suite_name=suite_name,
        dataset_version=dataset_version or "kb-live-v1",
    )
    if dataset_identity_override:
        allowed = {"suite_name", "dataset_version", "dataset_hash"}
        identity = {**identity, **{key: str(value) for key, value in dataset_identity_override.items() if key in allowed}}
    previous, knowledge_changed = await _previous_run(
        db,
        kb_id=kb_id,
        suite_name=identity["suite_name"],
        dataset_hash=identity["dataset_hash"],
        pinned_business_date=business_date if business_date_pinned else None,
        served_versions_sha256=served.sha256 if served is not None else None,
    ) if baseline_selection == "previous" else (None, False)
    knowledge_changed = knowledge_changed or knowledge_changed_override
    judge_settings = _judge_runtime(runtime_settings, strict=strict_judge) if run_generation else None
    same_model_judging = False
    if strict_judge and judge_settings is not None:
        judge_identity = (
            str(judge_settings.get("llm_provider") or ""),
            str(judge_settings.get("llm_model") or ""),
        )
        same_model_judging = judge_identity == (candidate_provider, candidate_model)
        if not allow_same_model_judge and (
            same_model_judging or model_family(judge_identity[1]) == model_family(candidate_model)
        ):
            raise RuntimeError("eval_judge_not_independent")
    details: list[dict] = []
    total_latency = 0
    scored = 0
    hits = 0
    recall_sum = 0.0
    ndcg_sum = 0.0
    ndcg_scored = 0
    evidence_coverage_values: list[float] = []
    reciprocal_rank_sum = 0.0

    # 生成侧指标累加器(仅 run_generation 时填充)。
    faith_vals: list[float] = []
    citation_vals: list[float] = []
    citation_coverage_vals: list[float] = []
    relevancy_vals: list[float] = []
    precision_vals: list[float] = []
    total_cost = 0.0
    engine_cost_total = 0.0
    total_token_in = 0
    total_token_out = 0
    first_token_latencies: list[int] = []
    answer_correctness_vals: list[float] = []
    expected_refusals = 0
    predicted_refusals = 0
    correctly_refused = 0
    semantic_refusal_scored = 0
    case_latencies: list[int] = []
    eval_started_at = datetime.now(timezone.utc)
    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.commit()
    model = candidate_model
    execution_engine = rag_engine or RagExecutionEngine()

    with use_execution_meter(call_limit=max(100, len(questions) * 100)) as meter:
        for question in questions:
            judge_record_start = len(meter.records)
            case_started = time.perf_counter()
            started = time.perf_counter()
            completed: RagCompleted | None = None
            first_token_ms: int | None = None
            if run_generation:
                from app.evaluation.capture import capture_replay_inputs
                from contextlib import nullcontext
                with capture_replay_inputs() if quality_config is not None else nullcontext(None) as captured:
                    async for event in execution_engine.stream(
                        RagExecutionRequest(
                            db=db,
                            question=question.question,
                            kb_ids=[kb_id],
                            history=deepcopy(getattr(question, "history", None) or []),
                            memories=deepcopy(getattr(question, "memories", None) or [])[:runtime_settings.get("memory_limit", 30)],
                            runtime_settings=runtime_settings,
                            preview_version_ids=preview_ids or None,
                        )
                    ):
                        if isinstance(event, RagDelta) and first_token_ms is None:
                            first_token_ms = int((time.perf_counter() - started) * 1000)
                        elif isinstance(event, RagCompleted):
                            completed = event
                if completed is None:
                    raise RuntimeError("eval_rag_execution_incomplete")
                candidates = completed.candidates
                if first_token_ms is not None:
                    first_token_latencies.append(first_token_ms)
            else:
                candidates = await retrieve(
                    db,
                    question.question,
                    [kb_id],
                    top_k=effective_top_k,
                    runtime_settings=runtime_settings,
                    **({"preview_version_ids": preview_ids} if preview_ids else {}),
                )
            latency_ms = int((time.perf_counter() - started) * 1000)
            total_latency += latency_ms

            evidence = evidence_by_question[str(question.id)]
            groups = evidence.groups
            expected = evidence.expected
            # Rank metrics score retrieval hits only; same-section neighbours
            # added after ranking stay in the trace but never count as hits.
            retrieved_ids = [
                str(candidate.chunk_id)
                for candidate in candidates
                if getattr(candidate, "neighbor_of", None) is None
            ]
            candidate_traces = [_candidate_trace(candidate) for candidate in candidates]
            rank = next(
                (idx for idx, chunk_id in enumerate(retrieved_ids, start=1) if chunk_id in expected),
                None,
            )
            hit_chunk_ids = [chunk_id for chunk_id in retrieved_ids if chunk_id in expected]
            coverage = _evidence_coverage(retrieved_ids, groups) if groups is not None else None
            passage_ndcg_applicable = groups is None or bool(groups) and all(len(group) == 1 for group in groups)
            case_ndcg = None
            if evidence.unscorable_reason is not None:
                failure_reason = "unscorable"
            elif not expected:
                failure_reason = "unscored"
            elif rank is None:
                failure_reason = "miss"
            else:
                failure_reason = "hit"
            if expected:
                scored += 1
                case_recall = coverage["recall_at_k"] if coverage else len(set(hit_chunk_ids)) / len(expected)
                recall_sum += case_recall
                if passage_ndcg_applicable:
                    first_positions = {}
                    for index, chunk_id in enumerate(retrieved_ids):
                        first_positions.setdefault(chunk_id, index)
                    dcg = sum(
                        1 / math.log2(index + 2)
                        for index, chunk_id in enumerate(retrieved_ids)
                        if chunk_id in expected
                        and (groups is None or first_positions[chunk_id] == index)
                    )
                    ideal_count = min(len(expected), len(retrieved_ids))
                    ideal_dcg = sum(1 / math.log2(index + 2) for index in range(ideal_count))
                    ndcg_sum += dcg / ideal_dcg if ideal_dcg else 0.0
                    ndcg_scored += 1
                    case_ndcg = dcg / ideal_dcg if ideal_dcg else 0.0
                if coverage:
                    evidence_coverage_values.append(coverage["evidence_discounted_coverage_at_k"])
                if rank is not None:
                    hits += 1
                    reciprocal_rank_sum += 1 / rank

            detail = {
                "case_id": str(question.case_id or question.id),
                "question_id": str(question.id),
                "question": question.question,
                "question_type": question.question_type or "text",
                "expected_chunk_ids": list(expected),
                "retrieved_chunk_ids": retrieved_ids,
                "citation_hit_chunk_ids": hit_chunk_ids,
                "hit_rank": rank,
                "hit_at_k": (1.0 if rank is not None else 0.0) if expected else None,
                "recall_at_k": case_recall if expected else None,
                "ndcg_at_k": case_ndcg,
                "mrr": (1 / rank if rank is not None else 0.0) if expected else None,
                "failure_reason": failure_reason,
                "evidence_source": evidence.source,
                "candidates": candidate_traces,
                "latency_ms": latency_ms,
                "first_token_latency_ms": first_token_ms,
                "first_token_may_be_provisional": True,
                "response_completion_latency_ms": latency_ms if run_generation else None,
            }
            if evidence.unscorable_reason is not None:
                detail["unscorable_reason"] = evidence.unscorable_reason
            if evidence.anchor_mapping is not None:
                detail["anchor_mapping"] = evidence.anchor_mapping
            if coverage is not None:
                detail.update(coverage)
                detail["expected_evidence_groups"] = [sorted(group) for group in groups]
                detail["passage_ndcg_applicable"] = passage_ndcg_applicable
                if not passage_ndcg_applicable:
                    detail["passage_ndcg_unscored_reason"] = (
                        "equivalent_chunk_alternatives" if groups else "no_positive_anchors"
                    )
                detail["retrieval_scoring"] = "anchor_equivalence_groups"

            if run_generation and completed is not None:
                gen_candidates = completed.candidates[:max_gen]
                detail["generation_context_limit"] = max_gen
                detail["generation_context_count"] = len(gen_candidates)
                messages = completed.messages
                answer = completed.answer
                expected_refusal = question.question_type == "refusal"
                expected_refusals += int(expected_refusal)
                token_in = completed.token_in or estimate_tokens(
                    "\n".join(item.get("content", "") for item in messages)
                )
                token_out = completed.token_out or estimate_tokens(answer)
                execution_cost = completed.execution.get("cost")
                cost = (
                    float(execution_cost)
                    if execution_cost is not None
                    else estimate_cost(model, token_in, token_out)
                )
                total_cost += cost
                engine_cost_total += cost
                total_token_in += token_in
                total_token_out += token_out

                context_text = build_context_block(gen_candidates)
                expected_or_none = expected or None
                scorer_settings = judge_settings or runtime_settings
                # The delivered answer is renumbered by appearance, so `[n]`
                # maps to verification.citations[n-1], not to packed order.
                citation_sources = list(completed.verification.citations)
                cited = align_citations(answer, citation_sources)
                detail.update(
                    generated_answer=answer,
                    cited_chunk_ids=[str(cand.chunk_id) for cand in cited],
                    cost=cost,
                    token_in=token_in,
                    token_out=token_out,
                    rag_path=completed.execution.get("path"),
                    rag_route=completed.route,
                    rag_corrections=completed.execution.get("corrections", 0),
                    verification_status=completed.verification.status,
                    verification_reason=completed.verification.reason,
                    expected_refusal=expected_refusal,
                    predicted_refusal=None,
                )
                if quality_config is not None:
                    frozen_inputs = captured.snapshot()
                    generation_inputs = frozen_inputs.get("module_invocations", {}).get("generation", [])
                    detail["replay_input"] = {
                        **frozen_inputs,
                        "question": question.question,
                        "history": deepcopy(getattr(question, "history", None) or []),
                        "memories": deepcopy(getattr(question, "memories", None) or []),
                        "context": context_text, "messages": deepcopy(generation_inputs[-1]["messages"] if generation_inputs else messages), "answer": answer,
                        "turn_trace": deepcopy(completed.turn_trace),
                        "candidates": [{"chunk_id": str(c.chunk_id), "document_id": str(c.document_id),
                                        "document_version_id": str(c.document_version_id), "content": c.content,
                                        "score": c.score} for c in gen_candidates],
                    }
                faithfulness_diagnostics: dict[str, Any] = {}
                detail["context_precision_mode"] = (
                    "gold_chunk_match" if expected_or_none else "semantic_relevance"
                )
                detail["metric_contract_version"] = METRIC_CONTRACT_VERSION
                scorers = (
                    ("faithfulness", partial(
                        faithfulness, answer, context_text, scorer_settings, strict=strict_judge,
                        diagnostics=faithfulness_diagnostics,
                        question=question.question,
                    )),
                    ("answer_relevancy", partial(
                        answer_relevancy, question.question, answer, scorer_settings, strict=strict_judge,
                    )),
                    ("context_precision", partial(
                        context_precision, question.question, gen_candidates, expected_or_none,
                        scorer_settings, strict=strict_judge,
                    )),
                    # This diagnostic does not replace the Judge's check of
                    # each actual claim-to-citation relationship.
                    ("expected_chunk_citation_accuracy", partial(
                        citation_accuracy, question.question, cited, expected_or_none,
                        scorer_settings, strict=strict_judge,
                    )),
                    ("citation_accuracy", partial(
                        citation_support_accuracy, answer, citation_sources, scorer_settings,
                        strict=strict_judge,
                    )),
                    ("answer_correctness", partial(
                        answer_assessment, question.question, answer, question.expected_answer,
                        context_text, scorer_settings, strict=strict_judge,
                        scoring_rubric=getattr(question, "scoring_rubric", None),
                        refusal=question.question_type == "refusal",
                    )),
                )
                deadline = get_scoring_deadline()
                scoring_started = time.perf_counter()
                try:
                    if deadline is not None:
                        call_plan = plan_judge_calls(
                            answer=answer, candidates=gen_candidates, cited=cited,
                            expected_ids=expected_or_none, expected_answer=question.expected_answer,
                        )
                        # Preserve every model-free score even if no Judge can
                        # start. Use the original metric functions and branches.
                        detail["citation_coverage"] = citation_coverage(answer, len(gen_candidates))
                        for name, score in scorers:
                            if call_plan[name] == 0:
                                detail[name] = await score()
                                if name == "faithfulness":
                                    detail["faithfulness_diagnostics"] = dict(faithfulness_diagnostics)
                                    detail["faithfulness_factual"] = faithfulness_diagnostics.get("factual_score")
                        detail["scoring_budget"] = deadline.check_remaining_calls(
                            call_plan, completed_metrics=detail,
                        )
                    scored_model_metric = False
                    for name, score in scorers:
                        if name in detail:
                            continue
                        if deadline is not None and scored_model_metric:
                            detail["scoring_budget"] = deadline.check_remaining_calls(
                                call_plan, completed_metrics=detail, phase=f"before_{name}",
                            )
                        value = await score()
                        if name == "answer_correctness":
                            detail[name] = (float(value["correctness"])
                                            if value["correctness"] is not None else None)
                            detail["semantic_refusal"] = value["semantic_refusal"]
                            detail["predicted_refusal"] = value["semantic_refusal"]
                        else:
                            detail[name] = value
                        if name == "faithfulness":
                            # Diagnostics are generated by the same claim judgments,
                            # with no second Judge request. Older scorer doubles may
                            # return only a scalar; derive only unambiguous cases.
                            if not faithfulness_diagnostics:
                                claims = split_claims(answer)
                                facts = factual_claims(answer)
                                faithfulness_diagnostics.update(
                                    total_claims=len(claims), factual_claims=len(facts),
                                    refusal_notice_claims=len(claims) - len(facts),
                                    factual_score=value if facts and len(facts) == len(claims) else None,
                                )
                            detail["faithfulness_diagnostics"] = dict(faithfulness_diagnostics)
                            detail["faithfulness_factual"] = faithfulness_diagnostics.get("factual_score")
                        scored_model_metric = True
                        if name == "citation_accuracy" and "citation_coverage" not in detail:
                            detail["citation_coverage"] = citation_coverage(answer, len(gen_candidates))
                    if deadline is not None:
                        detail["scoring_budget"] = deadline.check_remaining_calls(
                            call_plan, completed_metrics=detail, phase="scoring_completed",
                        )
                    faith = detail["faithfulness"]
                    relevancy = detail["answer_relevancy"]
                    precision = detail["context_precision"]
                    cite_acc = detail["citation_accuracy"]
                    cite_coverage = detail["citation_coverage"]
                    correctness = detail["answer_correctness"]
                    if isinstance(detail.get("semantic_refusal"), bool):
                        semantic_refusal_scored += 1
                        predicted_refusals += int(detail["semantic_refusal"])
                        correctly_refused += int(expected_refusal and detail["semantic_refusal"])
                except BaseException as exc:
                    code = getattr(exc, "code", None) or str(exc)
                    if isinstance(exc, asyncio.CancelledError):
                        code = "eval_scoring_cancelled"
                    elif not isinstance(exc, ModelBudgetExceededError) and (
                        not isinstance(code, str) or code not in _SCORING_ERROR_CODES
                    ):
                        code = "eval_scoring_failed"
                    detail["case_latency_ms"] = int((time.perf_counter() - case_started) * 1000)
                    detail["scoring_latency_ms"] = int((time.perf_counter() - scoring_started) * 1000)
                    detail["metric_unscored_reasons"] = {
                        name: code for name in _SCORING_METRIC_KEYS if name not in detail
                    }
                    if deadline is not None:
                        detail["scoring_budget"] = deadline.snapshot()
                        if detail.get("citation_accuracy") is None and not cited:
                            detail["metric_unscored_reasons"]["citation_accuracy"] = "no_valid_citations"
                        if detail.get("context_precision") is None and not gen_candidates:
                            detail["metric_unscored_reasons"]["context_precision"] = "no_retrieved_context"
                    partial_details = [dict(row) for row in [*details, detail]]
                    # A partial multi-question run has no full-run aggregate.
                    # The harness runs one question, where these are its actual
                    # retrieval/score values rather than a partial-suite mean.
                    partial_metrics = {
                        name: detail[name] for name in (
                            "recall_at_k", "hit_at_k", "ndcg_at_k", "mrr",
                            "evidence_discounted_coverage_at_k", *_SCORING_METRIC_KEYS,
                        ) if name in detail
                    } if len(questions) == 1 else {}
                    if not isinstance(exc, Exception) or isinstance(exc, ModelBudgetExceededError):
                        # Preserve cancellation and the API's typed budget/429
                        # handling. In particular, never swallow a day timeout.
                        exc.eval_partial_metrics = partial_metrics
                        exc.eval_partial_details = partial_details
                        raise
                    raise EvalScoringError(code, metrics=partial_metrics, details=partial_details) from exc

                detail["scoring_latency_ms"] = int((time.perf_counter() - scoring_started) * 1000)

                if faith is not None:
                    faith_vals.append(faith)
                if cite_acc is not None:
                    citation_vals.append(cite_acc)
                if cite_coverage is not None:
                    citation_coverage_vals.append(cite_coverage)
                if relevancy is not None:
                    relevancy_vals.append(relevancy)
                if precision is not None:
                    precision_vals.append(precision)
                if correctness is not None:
                    answer_correctness_vals.append(correctness)

            detail["case_latency_ms"] = int((time.perf_counter() - case_started) * 1000)
            for field_name in ("split", "tags", "case_category", "source_kind"):
                if (field_value := getattr(question, field_name, None)) is not None:
                    detail[field_name] = deepcopy(field_value)
            if quality_config is not None and run_generation:
                from app.evaluation.quality import assess_quality
                quality_started = time.perf_counter()
                detail["quality"] = await assess_quality(
                    question=question.question, answer=detail.get("generated_answer", ""),
                    expected_answer=question.expected_answer, context=context_text,
                    rubric=getattr(question, "scoring_rubric", None), runtime=scorer_settings,
                    config=quality_config,
                    evidence={"verification_status": detail.get("verification_status"),
                              "verification_reason": detail.get("verification_reason"),
                              "execution": completed.execution if completed else {},
                              "citation_accuracy": detail.get("citation_accuracy"),
                              "answer_correctness": detail.get("answer_correctness")},
                )
                if detail.get("answer_correctness") == 0:
                    from app.evaluation.quality import case_quality
                    detail["quality"] = case_quality({**detail["quality"], "core_pass": False,
                        "reasons": [*detail["quality"]["reasons"], "answer_correctness_zero"]},
                        config=quality_config)
                from dataclasses import asdict
                from app.evaluation.quality import apply_execution_outcome, observed_rag_independence
                detail["judge_invocations"] = [asdict(r) for r in meter.records[judge_record_start:]
                                               if r.purpose == "eval_metric"]
                detail["independent_judge"] = observed_rag_independence(
                    completed.execution if completed else {}, detail["judge_invocations"])
                detail["quality"] = apply_execution_outcome(detail["quality"],
                    execution=completed.execution if completed else {},
                    verification_reason=detail.get("verification_reason"), config=quality_config)
                detail["scoring_latency_ms"] = detail.get("scoring_latency_ms", 0) + int(
                    (time.perf_counter() - quality_started) * 1000)
                detail["case_latency_ms"] = int((time.perf_counter() - case_started) * 1000)
            case_latencies.append(int(detail["case_latency_ms"]))
            if completed is not None:
                detail["execution"] = completed.execution
                for field in ("provider_ttft_ms", "provider_tpot_ms", "provider_output_span_ms",
                              "provider_token_out", "provider_ttft_reason", "provider_tpot_reason",
                              "provider_timing_basis", "usage_source"):
                    detail[field] = completed.execution.get(field)
            details.append(detail)
            if on_case_completed is not None:
                # The offline runner checkpoints finished cases before the
                # next provider call can fail or the budget day can expire.
                await on_case_completed(deepcopy(detail))

        metered_cost = meter.summary().cost

    hit_at_k = hits / scored if scored else None
    recall = recall_sum / scored if scored else None
    ndcg = ndcg_sum / ndcg_scored if ndcg_scored else None
    mrr = reciprocal_rank_sum / scored if scored else None
    avg_latency = int(total_latency / len(questions)) if questions else 0
    refusal_precision = (
        correctly_refused / predicted_refusals if predicted_refusals else 1.0
    ) if run_generation and semantic_refusal_scored == len(questions) else None
    refusal_recall = (
        correctly_refused / expected_refusals if expected_refusals else 1.0
    ) if run_generation and semantic_refusal_scored == len(questions) else None

    # 生成评测才有意义的指标:未运行生成时一律 None(不再把 citation_accuracy 假填为 recall)。
    faithfulness_score = _mean(faith_vals) if run_generation else None
    citation_accuracy_score = _mean(citation_vals) if run_generation else None
    aggregate = (
        {
            "faithfulness": faithfulness_score,
            "citation_accuracy": citation_accuracy_score,
            "citation_coverage": _mean(citation_coverage_vals),
            "answer_relevancy": _mean(relevancy_vals),
            "context_precision": _mean(precision_vals),
            "answer_correctness": _mean(answer_correctness_vals),
            "refusal_precision": refusal_precision,
            "refusal_recall": refusal_recall,
        }
        if run_generation
        else None
    )

    measured_cost = (
        engine_cost_total
        + (float(metered_cost) if metered_cost is not None else 0.0)
        + max(0.0, float(extra_cost))
        if run_generation
        else None
    )
    observations = metric_observations(details, planned_cases=len(questions))
    metrics = {
        "recall_at_k": recall,
        "hit_at_k": hit_at_k,
        "ndcg_at_k": ndcg,
        "mrr": mrr,
        "citation_accuracy": citation_accuracy_score,
        "faithfulness": faithfulness_score,
        "faithfulness_factual": observations["metrics"]["faithfulness_factual"]["value"] if run_generation else None,
        "answer_relevancy": aggregate.get("answer_relevancy") if aggregate else None,
        "context_precision": aggregate.get("context_precision") if aggregate else None,
        "answer_correctness": aggregate.get("answer_correctness") if aggregate else None,
        "refusal_precision": refusal_precision,
        "refusal_recall": refusal_recall,
        "semantic_refusal_scored": semantic_refusal_scored,
        "semantic_refusal_coverage": semantic_refusal_scored / len(questions) if questions else None,
        "tool_selection_accuracy": (agent_metrics or {}).get("tool_selection_accuracy"),
        "approval_safety_rate": (agent_metrics or {}).get("approval_safety_rate"),
        "total_cost": measured_cost,
        "p50_latency_ms": percentile(case_latencies, 0.50),
        "p95_latency_ms": percentile(case_latencies, 0.95),
        "p99_latency_ms": percentile(case_latencies, 0.99),
        "p50_first_token_latency_ms": percentile(first_token_latencies, 0.50),
        "p95_first_token_latency_ms": percentile(first_token_latencies, 0.95),
        "token_in": total_token_in if run_generation else None,
        "token_out": total_token_out if run_generation else None,
    }
    for segment in ("response_completion_latency_ms", "scoring_latency_ms"):
        values = [row[segment] for row in details if row.get(segment) is not None]
        metrics[f"{segment}_count"] = len(values)
        for label, quantile in (("p50", .5), ("p95", .95), ("p99", .99)):
            metrics[f"{label}_{segment}"] = percentile(values, quantile)
    if expected_evidence_groups is not None:
        metrics.update(
            evidence_discounted_coverage_at_k=_mean(evidence_coverage_values),
            evidence_scored_questions=len(evidence_coverage_values),
            passage_ndcg_scored_questions=ndcg_scored,
        )
    if strict_judge:
        _validate_strict_judge_outputs(metrics=metrics, details=details)
    previous_metrics = _legacy_metrics(previous) if previous is not None else None
    # Different knowledge is not a quality regression: the gate keeps its
    # absolute floors but does not compare against that run.
    baseline = (
        None if knowledge_changed else (baseline_metrics if baseline_metrics is not None else previous_metrics)
    )
    gate = evaluate_gate(metrics, baseline=baseline, **(
        {"skipped_relative_metrics": gate_skipped_relative_metrics}
        if gate_skipped_relative_metrics else {}
    )) if strict_judge and not same_model_judging else {
        "status": "not_applicable",
        "comparison": compare_metrics(metrics, baseline),
        "failures": [],
    }
    if same_model_judging:
        gate["reason"] = "same_model_judging_is_not_independent_validation"
    quality = None
    if quality_config is not None and run_generation:
        from app.evaluation.quality import aggregate_quality
        independent = bool(details) and all(row.get("independent_judge") for row in details)
        quality = aggregate_quality(
            [{"case_id": str(q.case_id or q.id)} for q in questions], details,
            config=quality_config, independent=independent,
        )
        gate = {**quality, "comparison": compare_metrics(metrics, baseline)}
    comparison = gate.get("comparison") or compare_metrics(metrics, baseline)
    if knowledge_changed:
        # Deltas stay visible, labelled as a knowledge change.
        comparison = {**compare_metrics(metrics, baseline_metrics if baseline_metrics is not None else previous_metrics), "knowledge_changed": True}
    elif previous is not None:
        comparison = {**comparison, "knowledge_changed": False}
    scoring_coverage = {
        "questions": len(questions),
        "scored": scored,
        "unscorable": len(unscorable),
        "unscorable_reasons": dict(Counter(unscorable.values())),
        "unannotated": unannotated,
        "observations": observations,
    }
    run = _build_eval_run(
        kb_id=kb_id,
        effective_top_k=effective_top_k,
        runtime_settings=runtime_settings,
        recall=recall,
        hit_at_k=hit_at_k,
        ndcg=ndcg,
        mrr=mrr,
        citation_accuracy_score=citation_accuracy_score,
        faithfulness_score=faithfulness_score,
        avg_latency=avg_latency,
        measured_cost=measured_cost,
        total_cost=total_cost,
        details=details,
        questions=questions,
        scored=scored,
        run_generation=run_generation,
        aggregate=aggregate,
        identity=identity,
        judge_settings=judge_settings,
        candidate_provider=candidate_provider,
        candidate_model=candidate_model,
        metrics=metrics,
        comparison=comparison,
        gate=gate,
        previous=previous,
        eval_started_at=eval_started_at,
        business_date=business_date,
        business_date_pinned=business_date_pinned,
        answer_prompt_override=getattr(execution_engine, "answer_prompt_manifest", None),
        served=served,
        preview_version_ids=preview_ids,
        scoring_coverage=scoring_coverage,
        baseline_provenance={**(baseline_provenance or {}), "selection": baseline_selection,
                             "local_run_id": str(previous.id) if previous is not None else None},
    )
    if quality is not None:
        run.detail = {**run.detail, "quality": quality, "evaluation_config": quality_config}
    if platform_task_id is not None:
        run.config = {**run.config, "evaluation_task_id": str(platform_task_id)}
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return run
