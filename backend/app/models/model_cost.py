import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Index, Numeric, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class ModelCostBucket(TimestampMixin, Base):
    """One concurrency-safe model-cost bucket per Asia/Shanghai calendar day."""

    __tablename__ = "model_cost_buckets"
    __table_args__ = (
        CheckConstraint("spent_cost >= 0", name="ck_model_cost_buckets_spent_nonnegative"),
        CheckConstraint("reserved_cost >= 0", name="ck_model_cost_buckets_reserved_nonnegative"),
    )

    budget_date: Mapped[date] = mapped_column(Date, primary_key=True)
    spent_cost: Mapped[Decimal] = mapped_column(Numeric(20, 10), default=Decimal("0"))
    reserved_cost: Mapped[Decimal] = mapped_column(Numeric(20, 10), default=Decimal("0"))


class UserCostBucket(TimestampMixin, Base):
    """A user's daily share of the existing reservation/settlement ledger."""

    __tablename__ = "user_cost_buckets"
    __table_args__ = (
        CheckConstraint("spent_cost >= 0", name="ck_user_cost_buckets_spent_nonnegative"),
        CheckConstraint("reserved_cost >= 0", name="ck_user_cost_buckets_reserved_nonnegative"),
        CheckConstraint("limit_snapshot >= 0", name="ck_user_cost_buckets_limit_nonnegative"),
        CheckConstraint("carry_in_debt >= 0", name="ck_user_cost_buckets_debt_nonnegative"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    budget_date: Mapped[date] = mapped_column(Date, primary_key=True)
    spent_cost: Mapped[Decimal] = mapped_column(Numeric(20, 10), default=Decimal("0"))
    reserved_cost: Mapped[Decimal] = mapped_column(Numeric(20, 10), default=Decimal("0"))
    limit_snapshot: Mapped[Decimal] = mapped_column(Numeric(20, 10), default=Decimal("0"))
    carry_in_debt: Mapped[Decimal] = mapped_column(Numeric(20, 10), default=Decimal("0"))


class ModelCostEntry(UUIDMixin, TimestampMixin, Base):
    """Reservation and final settlement for one generation request."""

    __tablename__ = "model_cost_entries"
    __table_args__ = (
        CheckConstraint("reserved_cost >= 0", name="ck_model_cost_entries_reserved_nonnegative"),
        CheckConstraint("actual_cost >= 0", name="ck_model_cost_entries_actual_nonnegative"),
        CheckConstraint(
            "(token_cache_read IS NULL OR token_cache_read >= 0) "
            "AND (token_cache_write IS NULL OR token_cache_write >= 0)",
            name="ck_model_cost_entries_cache_tokens_nonnegative",
        ),
        CheckConstraint(
            "request_fingerprint IS NULL OR char_length(request_fingerprint) = 64",
            name="ck_model_cost_entries_request_fingerprint_length",
        ),
        Index("ix_model_cost_entries_status_expires", "status", "expires_at"),
        Index("ix_model_cost_entries_request_id", "request_id"),
        Index("ix_model_cost_entries_idempotency_key", "idempotency_key"),
    )

    budget_date: Mapped[date] = mapped_column(
        Date,
        ForeignKey("model_cost_buckets.budget_date", ondelete="RESTRICT"),
        index=True,
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="SET NULL"), nullable=True, index=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    provider_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("provider_connections.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    price_quote_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("model_price_quotes.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    provider_call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, unique=True
    )
    reservation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, unique=True
    )
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    purpose: Mapped[str] = mapped_column(index=True)
    provider: Mapped[str]
    model: Mapped[str]
    input_bytes: Mapped[int]
    max_output_tokens: Mapped[int]
    reserved_cost: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    actual_cost: Mapped[Decimal] = mapped_column(Numeric(20, 10), default=Decimal("0"))
    token_in: Mapped[int | None] = mapped_column(nullable=True)
    token_out: Mapped[int | None] = mapped_column(nullable=True)
    # Parts of token_in the provider reported as cache reads and writes.
    token_cache_read: Mapped[int | None] = mapped_column(nullable=True)
    token_cache_write: Mapped[int | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(default="reserved")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    charge_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    billing_mode: Mapped[str] = mapped_column(String(24), default="per_token")
    cost_basis: Mapped[str] = mapped_column(String(32), default="legacy")
    input_unit_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    output_unit_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    request_unit_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    cache_read_unit_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    cache_write_unit_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
