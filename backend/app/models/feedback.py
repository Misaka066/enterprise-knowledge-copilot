import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class Feedback(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "feedbacks"

    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("messages.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    # answer_rating: the user evaluated a delivered answer (rating is set).
    # issue_report: the user reports an unresolved turn such as a refusal,
    # partial coverage or a system failure (reason is set, rating is NULL).
    # The two kinds must never share a denominator in experience metrics.
    kind: Mapped[str] = mapped_column(
        String(24), default="answer_rating", server_default="answer_rating"
    )
    rating: Mapped[str | None] = mapped_column(String(), nullable=True)  # useful | not_useful
    reason: Mapped[str] = mapped_column(String(64), default="", server_default="")
    comment: Mapped[str] = mapped_column(Text, default="")


class FeedbackCase(UUIDMixin, TimestampMixin, Base):
    """One intake record per reported turn (O-02).

    The case carries a redacted snapshot of the reported turn so handlers
    triage from that one turn, never from the reporter's conversation, and
    so the record outlives the conversation, the feedback row and the
    knowledge base (every link is ``SET NULL``, only the workspace cascades).
    """

    __tablename__ = "feedback_cases"
    __table_args__ = (
        UniqueConstraint("feedback_id", name="uq_feedback_cases_feedback_id"),
        Index("ix_feedback_cases_workspace_status", "workspace_id", "status"),
    )

    feedback_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("feedbacks.id", ondelete="SET NULL"), nullable=True
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    knowledge_base_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_bases.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Conversation scope at report time; regression re-asks within it.
    scope_knowledge_base_ids: Mapped[list] = mapped_column(JSONB, default=list)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("messages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    reporter_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    source_kind: Mapped[str] = mapped_column(
        String(24), default="issue_report", server_default="issue_report"
    )  # issue_report | not_useful_rating
    reporter_reason: Mapped[str] = mapped_column(String(64), default="", server_default="")
    reporter_comment: Mapped[str] = mapped_column(Text, default="", server_default="")
    question_text: Mapped[str] = mapped_column(Text, default="", server_default="")
    # What a regression or an evaluation case re-asks. ``question_text`` stays
    # the reporter's words for display; a follow-up turn is re-asked through
    # its standalone question, or waits for a handler to complete it (W-03).
    regression_question: Mapped[str] = mapped_column(Text, default="", server_default="")
    regression_question_source: Mapped[str] = mapped_column(
        String(20), default="original", server_default="original"
    )  # original | standalone | manual | needs_completion
    answer_text: Mapped[str] = mapped_column(Text, default="", server_default="")
    verification_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    verification_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    citations: Mapped[list] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(String(24), default="open", server_default="open")
    category: Mapped[str] = mapped_column(String(32), default="", server_default="")
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    linked_document_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("document_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The fix is "this document at this version or later" (W-04): a newer
    # published version of the same document keeps the fix, and deleting the
    # document clears ``linked_document_id`` so a case cannot close on it.
    linked_document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    linked_min_version_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Set on a resolved case whose fix document was superseded, deleted or had
    # its applicability changed; the case is not reopened automatically.
    fix_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fix_changed_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    linked_eval_question_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("eval_questions.id", ondelete="SET NULL"), nullable=True
    )
    regression_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    regression_status: Mapped[str] = mapped_column(
        String(16), default="not_run", server_default="not_run"
    )  # not_run | pending | passed | failed
    regression_detail: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    regression_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    handler_note: Mapped[str] = mapped_column(Text, default="", server_default="")
    user_visible_reply: Mapped[str] = mapped_column(Text, default="", server_default="")
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_transition_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
