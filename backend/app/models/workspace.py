import uuid
from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class Workspace(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "workspaces"
    __table_args__ = (
        Index(
            "uq_workspaces_personal_owner",
            "owner_id",
            unique=True,
            postgresql_where="workspace_type = 'personal'",
        ),
    )

    name: Mapped[str]
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    workspace_type: Mapped[str] = mapped_column(String(16), default="team")  # personal | team | legacy


class WorkspaceMember(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "workspace_members"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id"),
        Index(
            "uq_workspace_members_single_owner",
            "workspace_id",
            unique=True,
            postgresql_where=text("role = 'owner'"),
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16), default="member")


class WorkspaceAiPolicy(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "workspace_ai_policies"
    __table_args__ = (UniqueConstraint("workspace_id"),)

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    daily_budget: Mapped[float] = mapped_column(Numeric(20, 10), default=0)
    soft_threshold_percent: Mapped[int] = mapped_column(default=80)
    hard_threshold_percent: Mapped[int] = mapped_column(default=120)
    primary_provider: Mapped[str] = mapped_column(String(32), default="")
    primary_model: Mapped[str] = mapped_column(String(128), default="")
    fallback_provider: Mapped[str] = mapped_column(String(32), default="")
    fallback_model: Mapped[str] = mapped_column(String(128), default="")
    primary_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("provider_connections.id", ondelete="RESTRICT"),
        nullable=True,
    )
    fallback_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("provider_connections.id", ondelete="RESTRICT"),
        nullable=True,
    )
    max_prompt_tokens: Mapped[int] = mapped_column(default=6000)
    max_output_tokens: Mapped[int] = mapped_column(default=4096)
    override_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    override_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)


class WorkspaceCostBucket(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "workspace_cost_buckets"
    __table_args__ = (UniqueConstraint("workspace_id", "budget_date"),)

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    budget_date: Mapped[date] = mapped_column(Date, index=True)
    spent_cost: Mapped[float] = mapped_column(Numeric(20, 10), default=0)
    reserved_cost: Mapped[float] = mapped_column(Numeric(20, 10), default=0)
