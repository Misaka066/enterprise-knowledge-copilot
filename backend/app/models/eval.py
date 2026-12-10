import uuid
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class EvalQuestion(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "eval_questions"

    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    question: Mapped[str] = mapped_column(Text)
    question_type: Mapped[str] = mapped_column(default="text")
    # Imported production suites use stable case IDs and text anchors. Chunk
    # UUIDs remain derived runtime data because a re-ingest legitimately changes
    # them.
    case_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    suite_name: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    dataset_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    evidence_anchors: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    expected_doc_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    expected_chunk_ids: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    expected_answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    # {"required": [...], "optional": [...], "forbidden": [...]}; the judge
    # decides on these rules, the reference answer only illustrates them.
    scoring_rubric: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class EvalRun(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "eval_runs"

    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    config: Mapped[dict | None] = mapped_column(JSONB, nullable=True)  # 检索参数快照
    recall_at_k: Mapped[float | None] = mapped_column(Float, nullable=True)
    hit_at_k: Mapped[float | None] = mapped_column(Float, nullable=True)
    ndcg_at_k: Mapped[float | None] = mapped_column(Float, nullable=True)
    mrr: Mapped[float | None] = mapped_column(Float, nullable=True)
    citation_accuracy: Mapped[float | None] = mapped_column(Float, nullable=True)
    faithfulness: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    detail: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="completed", index=True)
    suite_name: Mapped[str] = mapped_column(String(128), default="kb-live", index=True)
    dataset_version: Mapped[str] = mapped_column(String(128), default="kb-live-v1")
    dataset_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    candidate_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    candidate_model: Mapped[str | None] = mapped_column(String(256), nullable=True)
    judge_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    judge_model: Mapped[str | None] = mapped_column(String(256), nullable=True)
    prompt_manifest: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    tool_schema_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tool_schema_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metrics: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    comparison: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    gate: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    baseline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("eval_runs.id", ondelete="SET NULL"), nullable=True
    )
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    answer_correctness: Mapped[float | None] = mapped_column(Float, nullable=True)
    tool_selection_accuracy: Mapped[float | None] = mapped_column(Float, nullable=True)
    approval_safety_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    p50_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    p95_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    p99_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
