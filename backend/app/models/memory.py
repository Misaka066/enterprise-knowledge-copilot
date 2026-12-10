"""跨会话记忆的可审计持久化模型。"""
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class Memory(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "memories"
    # PostgreSQL treats NULL values as distinct in a normal unique constraint.  The
    # two scope-specific partial indexes below are therefore deliberate: private
    # memories are keyed by owner, shared memories by workspace, and only one
    # active value for a key may exist in either scope.
    __table_args__ = (
        Index(
            "uq_memories_active_private_key",
            "owner_id",
            "memory_key",
            unique=True,
            postgresql_where="scope = 'global_private' AND status = 'active' AND workspace_id IS NULL",
        ),
        Index(
            "uq_memories_active_shared_key",
            "workspace_id",
            "memory_key",
            unique=True,
            postgresql_where="scope = 'workspace_shared' AND status = 'active' AND owner_id IS NULL",
        ),
    )

    scope: Mapped[str] = mapped_column(String(32))  # global_private | workspace_shared
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True, index=True
    )
    memory_type: Mapped[str] = mapped_column(String(32))
    memory_key: Mapped[str] = mapped_column(String(128), index=True)
    value: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(default=1.0)
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("messages.id", ondelete="SET NULL"), nullable=True
    )
    source_agent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    metadata_json: Mapped[dict] = mapped_column(JSONB, default=dict)


class MemorySuppression(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "memory_suppressions"
    __table_args__ = (
        Index(
            "uq_memory_suppressions_private",
            "owner_id",
            "fingerprint",
            unique=True,
            postgresql_where="scope = 'global_private' AND workspace_id IS NULL",
        ),
        Index(
            "uq_memory_suppressions_shared",
            "workspace_id",
            "fingerprint",
            unique=True,
            postgresql_where="scope = 'workspace_shared' AND owner_id IS NULL",
        ),
    )

    scope: Mapped[str] = mapped_column(String(32))
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True, index=True
    )
    fingerprint: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(200), default="user_rejected")
