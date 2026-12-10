import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

Capability = Literal["llm", "embedding", "rerank", "vision", "ocr"]
BillingMode = Literal["per_token", "per_request", "subscription"]
QuoteStatus = Literal["candidate", "approved", "rejected", "superseded"]


class ManualModelPriceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_connection_id: uuid.UUID
    model: str = Field(min_length=1, max_length=256)
    capability: Capability
    billing_mode: BillingMode = "per_token"
    source_currency: str = Field(default="USD", min_length=3, max_length=3)
    source_input_price: Decimal | None = Field(default=None, ge=0)
    source_output_price: Decimal | None = Field(default=None, ge=0)
    source_request_price: Decimal | None = Field(default=None, ge=0)
    # Per-million prices for input tokens read from, or written to, the
    # provider's prompt cache. Left empty, cached tokens bill as input.
    source_cache_read_price: Decimal | None = Field(default=None, ge=0)
    source_cache_write_price: Decimal | None = Field(default=None, ge=0)
    source_ref: str = Field(default="manual", max_length=500)
    cost_basis: Literal["provider_price", "shadow_price"] = "provider_price"

    @model_validator(mode="after")
    def validate_rates(self) -> "ManualModelPriceCreate":
        if self.billing_mode == "per_token" and self.source_input_price is None:
            raise ValueError("per_token pricing requires source_input_price")
        if self.billing_mode != "per_token" and self.source_request_price is None:
            raise ValueError("request/subscription pricing requires source_request_price")
        if self.billing_mode != "per_token" and (
            self.source_cache_read_price is not None or self.source_cache_write_price is not None
        ):
            raise ValueError("cache prices apply to per_token pricing only")
        return self


class ModelPriceApprove(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fx_rate_to_usd: Decimal | None = Field(default=None, gt=0)


class ModelPriceQuoteOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    provider_connection_id: uuid.UUID
    model: str
    capability: Capability
    billing_mode: BillingMode
    source_type: str
    source_ref: str
    source_currency: str
    source_input_price: Decimal | None
    source_output_price: Decimal | None
    source_request_price: Decimal | None
    source_cache_read_price: Decimal | None = None
    source_cache_write_price: Decimal | None = None
    fx_rate_to_usd: Decimal | None
    input_price_usd: Decimal | None
    output_price_usd: Decimal | None
    request_price_usd: Decimal | None
    cache_read_price_usd: Decimal | None = None
    cache_write_price_usd: Decimal | None = None
    cost_basis: str
    status: QuoteStatus
    source_updated_at: datetime | None
    approved_by: uuid.UUID | None
    approved_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @computed_field
    @property
    def stale(self) -> bool:
        if self.source_type == "manual" or self.source_updated_at is None:
            return False
        value = self.source_updated_at
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value < datetime.now(timezone.utc) - timedelta(days=30)


class ModelPriceSyncOut(BaseModel):
    source: str
    checked_connections: int
    created_candidates: int
    unchanged_candidates: int
