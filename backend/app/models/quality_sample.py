import uuid
from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class QualitySample(UUIDMixin, TimestampMixin, Base):
    """One delivered answer sampled for independent quality scoring (Q-12).

    Holds a redacted snapshot of the turn and the judge's scores; the cited
    evidence is referenced by chunk id and content hash, never copied. Removed
    after ``expires_at`` unless the feedback case it opened is still active.
    """

    __tablename__ = "quality_samples"
    __table_args__ = (
        UniqueConstraint("message_id", name="uq_quality_samples_message_id"),
        Index("ix_quality_samples_sample_date", "sample_date"),
    )

    message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("messages.id", ondelete="SET NULL"), nullable=True
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False, index=True
    )
    knowledge_base_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="SET NULL"), nullable=True
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    # The Asia/Shanghai day whose answers this sample was drawn from.
    sample_date: Mapped[date] = mapped_column(Date, nullable=False)
    # scored | judge_failed | context_missing
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    question_text: Mapped[str] = mapped_column(Text, default="", server_default="")
    answer_text: Mapped[str] = mapped_column(Text, default="", server_default="")
    citations: Mapped[list] = mapped_column(JSONB, default=list)
    judge_provider: Mapped[str] = mapped_column(String(64), default="", server_default="")
    judge_model: Mapped[str] = mapped_column(String(128), default="", server_default="")
    scores: Mapped[dict] = mapped_column(JSONB, default=dict)
    low_score: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    low_score_reasons: Mapped[list] = mapped_column(JSONB, default=list)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    judge_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    feedback_case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("feedback_cases.id", ondelete="SET NULL"), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
