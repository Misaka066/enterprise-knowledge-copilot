import uuid
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.evaluation.anchors import EvidenceAnchorError, normalize_anchors

# A plain quote (imported suites) or a document anchor:
# {"document_id", "quote", "quote_sha256"?, "heading_path"?} (W-05).
EvidenceAnchor = str | dict[str, Any]


def _validated_anchors(value: list[EvidenceAnchor] | None) -> list[EvidenceAnchor] | None:
    try:
        return normalize_anchors(value)
    except EvidenceAnchorError as exc:
        raise ValueError(str(exc)) from exc


class EvalQuestionCreate(BaseModel):
    question: str
    question_type: str = "text"
    case_id: str | None = None
    suite_name: str | None = None
    dataset_version: str | None = None
    evidence_anchors: list[EvidenceAnchor] | None = Field(default=None, max_length=20)
    expected_doc_id: uuid.UUID | None = None
    expected_chunk_ids: list[str] | None = None
    expected_answer: str | None = None

    _anchors = field_validator("evidence_anchors")(_validated_anchors)


class EvalQuestionUpdate(BaseModel):
    """Complete a pending question: gold anchors and the expected answer."""

    question: str | None = Field(default=None, min_length=1)
    evidence_anchors: list[EvidenceAnchor] | None = Field(default=None, max_length=20)
    expected_doc_id: uuid.UUID | None = None
    expected_answer: str | None = None

    _anchors = field_validator("evidence_anchors")(_validated_anchors)


class EvalQuestionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    knowledge_base_id: uuid.UUID
    question: str
    question_type: str = "text"
    case_id: str | None = None
    suite_name: str | None = None
    dataset_version: str | None = None
    evidence_anchors: list[EvidenceAnchor] | None = None
    expected_doc_id: uuid.UUID | None
    expected_chunk_ids: list[str] | None
    expected_answer: str | None
    created_at: datetime


class EvalRunRequest(BaseModel):
    top_k: int | None = None
    run_generation: bool = False
    suite_name: str | None = None
    dataset_version: str | None = None
    # I-07: judge document applicability on this day instead of today, to
    # compare with a run that recorded it in config.business_date.
    business_date: date | None = None
    # W-05: owner-only pre-publish run; each indexed, pending version stands
    # in for its document's current version. Never used as a baseline.
    preview_version_ids: list[uuid.UUID] | None = Field(default=None, max_length=20)


class EvalRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    knowledge_base_id: uuid.UUID
    config: dict[str, Any] | None
    recall_at_k: float | None
    hit_at_k: float | None
    ndcg_at_k: float | None
    mrr: float | None
    citation_accuracy: float | None
    faithfulness: float | None
    avg_latency_ms: int | None
    total_cost: float | None
    detail: dict[str, Any] | None
    status: str = "completed"
    suite_name: str = "kb-live"
    dataset_version: str = "kb-live-v1"
    dataset_hash: str | None = None
    candidate_provider: str | None = None
    candidate_model: str | None = None
    judge_provider: str | None = None
    judge_model: str | None = None
    prompt_manifest: list[dict[str, Any]] | None = None
    tool_schema_version: str | None = None
    tool_schema_hash: str | None = None
    metrics: dict[str, Any] | None = None
    comparison: dict[str, Any] | None = None
    gate: dict[str, Any] | None = None
    baseline_run_id: uuid.UUID | None = None
    failure_reason: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    answer_correctness: float | None = None
    tool_selection_accuracy: float | None = None
    approval_safety_rate: float | None = None
    p50_latency_ms: int | None = None
    p95_latency_ms: int | None = None
    p99_latency_ms: int | None = None
    created_at: datetime
