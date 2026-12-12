import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class IngestJob(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "ingest_jobs"
    __table_args__ = (
        CheckConstraint(
            "(((type IN ('ingest', 'reindex', 'reparse') "
            "AND document_id IS NOT NULL "
            "AND document_version_id IS NOT NULL "
            "AND knowledge_base_id IS NULL) "
            "OR (type = 'extract_graph' "
            "AND document_id IS NULL "
            "AND document_version_id IS NULL "
            "AND knowledge_base_id IS NOT NULL)) IS TRUE)",
            name="ck_ingest_jobs_target_identity",
        ),
        Index(
            "uq_ingest_jobs_active_graph_per_kb",
            "knowledge_base_id",
            unique=True,
            postgresql_where=text(
                "type = 'extract_graph' AND status IN ('pending', 'running')"
            ),
        ),
        Index(
            "uq_ingest_jobs_active_document_version",
            "document_version_id",
            unique=True,
            postgresql_where=text(
                "document_version_id IS NOT NULL AND status IN ('pending', 'running')"
            ),
        ),
    )

    document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    document_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("document_versions.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    # 图谱构建是知识库级任务(无单一文档),用 knowledge_base_id 承载;document_id 为空。
    knowledge_base_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    # The initiating user owns all model spend produced by an async job.
    initiating_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Interactive requests are hard-capped. Already running asynchronous work
    # may use the bounded 20% overdraft represented by this marker.
    allow_user_budget_overdraft: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    type: Mapped[str] = mapped_column(default="ingest")  # ingest|reindex|reparse|extract_graph
    # pending|running|cancel_requested|cancelled|completed|failed
    status: Mapped[str] = mapped_column(default="pending")
    progress: Mapped[int] = mapped_column(default=0)  # 0-100
    progress_seq: Mapped[int] = mapped_column(default=0, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(default=0)
    retry_of_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ingest_jobs.id", ondelete="SET NULL"), unique=True
    )
    failure_kind: Mapped[str | None] = mapped_column(nullable=True)

    @property
    def manual_retry_allowed(self) -> bool:
        return (self.status == "failed" and not self.retryable and self.document_version_id is not None
                and self.failure_kind in {"exhausted", "enqueue_failed"})

    retryable: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
