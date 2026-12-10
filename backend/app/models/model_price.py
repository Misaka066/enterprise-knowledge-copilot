import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class ModelPriceQuote(UUIDMixin, TimestampMixin, Base):
    """A versioned candidate or approved price for one concrete provider model."""

    __tablename__ = "model_price_quotes"
    __table_args__ = (
        UniqueConstraint(
            "provider_connection_id",
            "model",
            "capability",
            "source_type",
            "fingerprint",
            name="uq_model_price_quotes_source_fingerprint",
        ),
        CheckConstraint(
            "capability IN ('llm','embedding','rerank','vision','ocr')",
            name="ck_model_price_quotes_capability",
        ),
        CheckConstraint(
            "billing_mode IN ('per_token','per_request','subscription')",
            name="ck_model_price_quotes_billing_mode",
        ),
        CheckConstraint(
            "status IN ('candidate','approved','rejected','superseded')",
            name="ck_model_price_quotes_status",
        ),
        Index(
            "uq_model_price_quotes_active",
            "provider_connection_id",
            "model",
            "capability",
            unique=True,
            postgresql_where=text("status = 'approved'"),
        ),
    )

    provider_connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("provider_connections.id", ondelete="CASCADE"), index=True
    )
    model: Mapped[str] = mapped_column(String(256), index=True)
    capability: Mapped[str] = mapped_column(String(24), index=True)
    billing_mode: Mapped[str] = mapped_column(String(24), default="per_token")
    source_type: Mapped[str] = mapped_column(String(32))
    source_ref: Mapped[str] = mapped_column(String(500), default="")
    source_currency: Mapped[str] = mapped_column(String(3), default="USD")
    source_input_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    source_output_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    source_request_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    # Prompt-cache prices per million tokens. Absent means cached tokens are
    # billed at the input price.
    source_cache_read_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    source_cache_write_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    fx_rate_to_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    input_price_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    output_price_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    request_price_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    cache_read_price_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    cache_write_price_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    cost_basis: Mapped[str] = mapped_column(String(24), default="provider_price")
    status: Mapped[str] = mapped_column(String(24), default="candidate", index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metadata_json: Mapped[dict] = mapped_column(JSONB, default=dict)
