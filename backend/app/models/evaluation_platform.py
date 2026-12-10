"""版本化知识和评测任务。"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from sqlalchemy import Date, DateTime, ForeignKey, Numeric, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base, UUIDMixin, TimestampMixin


class KnowledgeSnapshot(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_snapshots"
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(default="")
    business_date: Mapped[date] = mapped_column(Date)
    manifest: Mapped[dict] = mapped_column(JSONB, default=dict)
    content_hash: Mapped[str]
    status: Mapped[str] = mapped_column(default="available")


class EvalDataset(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "eval_datasets"
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str]
    kind: Mapped[str] = mapped_column(default="rag")
    draft_cases: Mapped[list] = mapped_column(JSONB, default=list)
    evaluation_config: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")


class EvalDatasetVersion(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "eval_dataset_versions"
    __table_args__ = (UniqueConstraint("dataset_id", "version_no"),)
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("eval_datasets.id", ondelete="CASCADE")
    )
    version_no: Mapped[int]
    cases: Mapped[list] = mapped_column(JSONB)
    dataset_hash: Mapped[str]
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_snapshots.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(default="rag")
    evaluation_config: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")


class EvaluationTask(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "evaluation_tasks"
    __table_args__ = (UniqueConstraint("knowledge_base_id", "requested_by_id", "idempotency_key"),)
    knowledge_base_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="SET NULL"), nullable=True, index=True
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    requested_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    dataset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("eval_dataset_versions.id", ondelete="SET NULL"), nullable=True
    )
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_snapshots.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(default="rag")
    status: Mapped[str] = mapped_column(default="queued", index=True)
    config: Mapped[dict] = mapped_column(JSONB, default=dict)
    baseline_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    eval_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("eval_runs.id", ondelete="SET NULL"), nullable=True
    )
    results: Mapped[list] = mapped_column(JSONB, default=list)
    summary: Mapped[dict] = mapped_column(JSONB, default=dict)
    max_cost_usd: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    spent_cost_usd: Mapped[Decimal] = mapped_column(Numeric(20, 10), default=0)
    reserved_cost_usd: Mapped[Decimal] = mapped_column(Numeric(20, 10), default=0)
    execution_token: Mapped[int] = mapped_column(default=0)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(nullable=True)
    idempotency_key: Mapped[str]
    experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("evaluation_experiments.id", ondelete="RESTRICT"), nullable=True)
    budget_domain_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("evaluation_budget_domains.id", ondelete="RESTRICT"), nullable=True)


class RegressionPolicy(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "regression_policies"
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("eval_dataset_versions.id", ondelete="CASCADE")
    )
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_snapshots.id", ondelete="SET NULL"), nullable=True
    )
    baseline_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    enabled: Mapped[bool] = mapped_column(default=False)
    triggers: Mapped[list] = mapped_column(JSONB, default=list)
    max_cost_usd: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    run_generation: Mapped[bool] = mapped_column(default=False)


class EvaluationEvent(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "evaluation_events"
    __table_args__ = (UniqueConstraint("knowledge_base_id", "event_type", "identity"),)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE")
    )
    event_type: Mapped[str]
    identity: Mapped[str]
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EvaluationBudgetDomain(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "evaluation_budget_domains"
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"), index=True)
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str]
    cap_usd: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    acceptance_reserve_usd: Mapped[Decimal] = mapped_column(Numeric(20, 10), default=30)


class EvaluationBudgetEntry(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "evaluation_budget_entries"
    __table_args__ = (UniqueConstraint("cost_entry_id"),)
    budget_domain_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("evaluation_budget_domains.id"), index=True)
    cost_entry_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("model_cost_entries.id"))
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("evaluation_tasks.id"))
    phase: Mapped[str] = mapped_column(default="development")
    reserved_usd: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    actual_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)


class EvaluationExperiment(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "evaluation_experiments"
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_bases.id"), index=True)
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str]
    dataset_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_dataset_versions.id"))
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("knowledge_snapshots.id"), nullable=True)
    budget_domain_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("evaluation_budget_domains.id"))
    definition: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(default="draft")


class EvaluationPromptRevision(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "evaluation_prompt_revisions"
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_bases.id"), index=True)
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str]
    module: Mapped[str]
    content: Mapped[str]
    content_hash: Mapped[str]


class EvaluationReview(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "evaluation_reviews"
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("evaluation_tasks.id"), index=True)
    case_id: Mapped[str]
    reviewer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    selection: Mapped[str]
    machine_quality: Mapped[dict] = mapped_column(JSONB)
    quality: Mapped[dict] = mapped_column(JSONB)
    reason: Mapped[str]


class EvaluationIssue(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "evaluation_issues"
    __table_args__ = (UniqueConstraint("task_id", "case_id"),)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_bases.id"), index=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("evaluation_tasks.id"))
    case_id: Mapped[str]
    category: Mapped[str] = mapped_column(default="evaluation")
    status: Mapped[str] = mapped_column(default="open")
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    feedback_case_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("feedback_cases.id"), nullable=True)
    fix: Mapped[dict] = mapped_column(JSONB, default=dict)
    regression_task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("evaluation_tasks.id"), nullable=True)
    note: Mapped[str] = mapped_column(default="")


class EvaluationSamplingPolicy(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "evaluation_sampling_policies"
    __table_args__ = (UniqueConstraint("knowledge_base_id"),)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_bases.id"))
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    enabled: Mapped[bool] = mapped_column(default=False)
    target_size: Mapped[int] = mapped_column(default=100)
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("eval_datasets.id"), nullable=True)
    next_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_result: Mapped[dict] = mapped_column(JSONB, default=dict)


class EvaluationSample(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "evaluation_samples"
    __table_args__ = (UniqueConstraint("knowledge_base_id", "source_message_id"),)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_bases.id"), index=True)
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL"), nullable=True)
    source_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    source_kind: Mapped[str]
    snapshot: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(default="pending")
    annotation: Mapped[dict] = mapped_column(JSONB, default=dict)
