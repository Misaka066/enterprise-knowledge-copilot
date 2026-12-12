import uuid
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class Conversation(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "conversations"

    # Compatibility mirror for single-KB conversations. Multi-KB conversations
    # use ConversationKnowledgeBase as their authoritative scope.
    knowledge_base_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    # Exact user + sid matching prevents a newly issued demo token from
    # observing a previous visitor's transient conversation.
    demo_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    title: Mapped[str] = mapped_column(default="")


class ConversationKnowledgeBase(Base):
    __tablename__ = "conversation_knowledge_bases"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_bases.id", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    )


class Message(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "messages"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    # Chat messages participate in RAG history. Task messages are rendered in
    # the same timeline but are intentionally excluded from prompt history.
    message_kind: Mapped[str] = mapped_column(String(16), default="chat", nullable=False)
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True, unique=True
    )
    role: Mapped[str]  # user | assistant
    content: Mapped[str] = mapped_column(Text)

    retrieval_trace_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    token_in: Mapped[int] = mapped_column(default=0)
    token_out: Mapped[int] = mapped_column(default=0)
    cost: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[int] = mapped_column(default=0)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    verification_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    verification_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verification_mode: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # Assistant turns only: the question the pipeline actually answered after
    # history/memory planning (redacted), and whether that question stands on
    # its own (original | planned | unresolved). Lets a feedback regression
    # re-ask the turn without the conversation around it (W-03).
    standalone_question: Mapped[str | None] = mapped_column(Text, nullable=True)
    question_resolution: Mapped[str | None] = mapped_column(String(16), nullable=True)


class MessageTrace(UUIDMixin, TimestampMixin, Base):
    """Structured record of how one assistant answer was produced (G-11).

    Ids, ranks, scores and hashes only: no chunk or answer text, and the
    rewritten question and subqueries are redacted. Read with the same access
    as the message; removed after ``expires_at`` unless a feedback case about
    the message still needs it.
    """

    __tablename__ = "message_traces"
    __table_args__ = (UniqueConstraint("message_id", name="uq_message_traces_message_id"),)

    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("messages.id", ondelete="CASCADE"), nullable=False
    )
    trace_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    trace: Mapped[dict] = mapped_column(JSONB, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class Citation(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "citations"
    __table_args__ = (UniqueConstraint("message_id", "citation_index", name="uq_citation_position"),)
    citation_index: Mapped[int | None] = mapped_column(nullable=True)

    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("messages.id", ondelete="CASCADE"), index=True
    )
    chunk_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chunks.id", ondelete="SET NULL"), nullable=True
    )
    score: Mapped[float] = mapped_column(Float, default=0.0)
    rerank_score: Mapped[float] = mapped_column(Float, default=0.0)
    snippet: Mapped[str] = mapped_column(Text, default="")
    page: Mapped[int] = mapped_column(default=0)
    heading_path: Mapped[str] = mapped_column(default="")
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source_document_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source_filename: Mapped[str] = mapped_column(default="")
    source_version_no: Mapped[int] = mapped_column(default=0)
    source_ref: Mapped[str] = mapped_column(default="")
    source_knowledge_base_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source_knowledge_base_name: Mapped[str] = mapped_column(default="")
    source_chunk_seq: Mapped[int] = mapped_column(default=0)
