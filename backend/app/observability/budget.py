"""Concurrency-safe daily generation budget and provider wrappers.

The ledger uses an Asia/Shanghai calendar date. Each external generation reserves a
conservative upper bound before the network request and settles it afterwards. Missing
usage, provider errors, cancelled streams, and expired reservations are charged at the
full reserved amount so a crash cannot silently release budget.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.model_cost import ModelCostBucket, ModelCostEntry, UserCostBucket
from app.models.user import User
from app.models.workspace import WorkspaceAiPolicy, WorkspaceCostBucket
from app.observability.cost_context import current_cost_attribution
from app.observability.cost import PRICES
from app.observability.metrics import observe_budget_circuit
from app.providers.base import (
    CallUsage,
    EmbeddingProvider,
    LLMProvider,
    LLMResult,
    OcrProvider,
    RerankProvider,
    VisionProvider,
    collect_call_usage,
)
from app.providers.gateway import ProviderCallContext, ProviderGateway, provider_gateway

logger = logging.getLogger(__name__)

# China has used a fixed UTC+08:00 offset since 1991. Keeping this in the standard
# library avoids a runtime dependency on the optional Windows ``tzdata`` package.
SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")
RESERVATION_TTL = timedelta(minutes=15)
MONEY_QUANTUM = Decimal("0.0000000001")
MILLION = Decimal("1000000")


def _default_session_factory() -> Any:
    # Lazy import keeps settings/schema unit tests independent from the asyncpg driver.
    from app.db import SessionLocal

    return SessionLocal()

PURPOSE_OUTPUT_TOKEN_CAPS: dict[str, int] = {
    "router": 512,
    "query_rewrite": 512,
    "memory_extract": 2048,
    "memory_match": 1024,
    "contextualizer": 1024,
    "eval_metric": 512,
    "verifier": 2048,
    "graph_extraction": 1024,
    "chat": 16384,
    "self_rag": 16384,
    "regenerate": 16384,
    "eval_generation": 16384,
    "vision": 2048,
    "ocr": 2048,
    "embedding": 1,
    "rerank": 1,
    "provider_probe": 16,
    "generation": 16384,
}


class ModelBudgetExceededError(RuntimeError):
    code = "model_budget_exhausted"

    def __init__(
        self,
        *,
        budget_date: date,
        limit: Decimal,
        spent: Decimal,
        reserved: Decimal,
        requested: Decimal,
    ) -> None:
        self.budget_date = budget_date.isoformat()
        self.limit = float(limit)
        self.spent = float(spent)
        self.reserved = float(reserved)
        self.requested = float(requested)
        super().__init__(f"Daily model budget exhausted for {self.budget_date}")


class WorkspaceBudgetExceededError(ModelBudgetExceededError):
    code = "workspace_budget_circuit_open"


class UserBudgetExceededError(ModelBudgetExceededError):
    code = "user_budget_exhausted"


class UserBudgetOverdraftExceededError(ModelBudgetExceededError):
    code = "user_budget_overdraft_exhausted"


class ModelPricingConfigurationError(ValueError):
    code = "model_pricing_not_configured"


class EmbeddingConnectionNotConfiguredError(ModelPricingConfigurationError):
    code = "embedding_connection_not_configured"


class EmbeddingPriceNotApprovedError(ModelPricingConfigurationError):
    code = "embedding_price_not_approved"


class EmbeddingModelUnavailableError(ModelPricingConfigurationError):
    code = "embedding_model_unavailable"


class ProviderCallIdentityConflict(RuntimeError):
    code = "provider_call_identity_conflict"


class ProviderCallAlreadySettled(RuntimeError):
    code = "provider_call_already_settled"


@dataclass(frozen=True)
class CostReservation:
    entry_id: uuid.UUID
    budget_date: date
    reserved_cost: Decimal
    input_price: Decimal
    output_price: Decimal
    provider_call_id: uuid.UUID | None = None
    reservation_id: uuid.UUID | None = None
    request_price: Decimal = Decimal("0")
    billing_mode: str = "per_token"
    cost_basis: str = "legacy"
    price_quote_id: uuid.UUID | None = None
    request_id: str | None = None
    idempotency_key: str | None = None
    request_fingerprint: str | None = None
    ledger_status: str = "reserved"
    replayed: bool = False
    # USD per million cached input tokens; ``None`` bills them as input.
    cache_read_price: Decimal | None = None
    cache_write_price: Decimal | None = None


def shanghai_budget_date(now: datetime | None = None) -> date:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(SHANGHAI).date()


def _money(value: Decimal | float | int | str) -> Decimal:
    return Decimal(str(value)).quantize(MONEY_QUANTUM)


def _optional_money(value: Decimal | float | int | str | None) -> Decimal | None:
    return None if value is None else _money(value)


def _runtime_float(runtime_settings: dict[str, Any], key: str, default: float = 0.0) -> float:
    value = runtime_settings.get(key, default)
    return float(default if value is None else value)


def budget_enabled(runtime_settings: dict[str, Any] | None) -> bool:
    # A zero platform/workspace limit means "unlimited", not "unmetered".
    # Externally billed providers must still create a user-attributed ledger
    # entry; registry factories separately exclude deterministic/local routes.
    return bool(runtime_settings)


def output_token_cap(
    runtime_settings: dict[str, Any],
    purpose: str,
    explicit_cap: int | None = None,
) -> int:
    configured = min(
        16384,
        max(256, int(runtime_settings.get("llm_max_output_tokens", 4096) or 4096)),
    )
    purpose_cap = PURPOSE_OUTPUT_TOKEN_CAPS.get(purpose, PURPOSE_OUTPUT_TOKEN_CAPS["generation"])
    if purpose == "eval_metric":
        purpose_cap = min(8192, max(256, int(runtime_settings.get(
            "eval_metric_max_output_tokens", purpose_cap))))
    if explicit_cap is not None:
        purpose_cap = min(purpose_cap, max(1, int(explicit_cap)))
    return min(configured, purpose_cap)


def resolve_model_prices(
    runtime_settings: dict[str, Any], provider: str, model: str
) -> tuple[Decimal, Decimal]:
    if provider in {"dev", "ollama"}:
        return Decimal("0"), Decimal("0")

    mode = str(runtime_settings.get("llm_pricing_mode") or "catalog")
    if mode == "custom":
        input_price = _money(_runtime_float(runtime_settings, "llm_input_cost_per_million"))
        output_price = _money(_runtime_float(runtime_settings, "llm_output_cost_per_million"))
        if input_price <= 0 or output_price <= 0:
            raise ModelPricingConfigurationError(
                "Custom input and output prices must both be greater than zero"
            )
        return input_price, output_price
    if mode != "catalog":
        raise ModelPricingConfigurationError(f"Unsupported llm_pricing_mode: {mode}")

    prices = PRICES.get(model)
    if prices is None:
        raise ModelPricingConfigurationError(
            f"No catalog price for model {model!r}; configure custom pricing"
        )
    return _money(prices[0]), _money(prices[1])


def _purpose_capability(
    purpose: str, runtime_settings: dict[str, Any] | None = None
) -> str:
    if purpose == "provider_probe":
        capability = str(
            (runtime_settings or {}).get("provider_probe_capability") or ""
        )
        if capability not in {"llm", "embedding", "rerank"}:
            raise ModelPricingConfigurationError(
                "Provider probe capability is required for pricing"
            )
        return capability
    return purpose if purpose in {"embedding", "rerank", "vision", "ocr"} else "llm"


def _runtime_connection_id(
    runtime_settings: dict[str, Any], capability: str
) -> Any:
    connection_key = {
        "embedding": "embedding_connection_id",
        "rerank": "rerank_connection_id",
        "vision": "vision_connection_id",
        "ocr": "ocr_connection_id",
    }.get(capability, "llm_connection_id")
    connection_id = runtime_settings.get(connection_key)
    if capability == "llm" and not connection_id:
        return runtime_settings.get("provider_connection_id")
    return connection_id


def resolve_runtime_pricing(
    runtime_settings: dict[str, Any], provider: str, model: str, purpose: str
) -> dict[str, Any]:
    if provider in {"dev", "ollama"}:
        return {
            "input_price": Decimal("0"),
            "output_price": Decimal("0"),
            "request_price": Decimal("0"),
            "billing_mode": "per_token",
            "cost_basis": "local",
            "price_quote_id": None,
            "cache_read_price": None,
            "cache_write_price": None,
        }
    capability = _purpose_capability(purpose, runtime_settings)
    connection_id = _runtime_connection_id(runtime_settings, capability)
    if connection_id:
        if capability == "embedding" and purpose != "provider_probe":
            configured_model = model.strip()
            available_models = {
                str(value).strip()
                for value in (
                    runtime_settings.get("embedding_available_models") or []
                )
                if str(value).strip()
            }
            if not configured_model or (
                available_models and configured_model not in available_models
            ):
                raise EmbeddingModelUnavailableError(
                    "The configured embedding model is unavailable on the selected connection"
                )
        key = f"{connection_id}:{capability}:{model.strip()}"
        approved_quotes = runtime_settings.get("approved_price_quotes") or {}
        quote = approved_quotes.get(key)
        if not quote:
            fallback = runtime_settings.get("provider_probe_fallback_price")
            if purpose != "provider_probe" or not isinstance(fallback, dict):
                if capability == "embedding":
                    raise EmbeddingPriceNotApprovedError(
                        "No approved price is configured for the embedding connection"
                    )
                raise ModelPricingConfigurationError(
                    f"No approved price for connection {connection_id}, capability {capability}, model {model!r}"
                )
            request_price = _money(fallback.get("request_price", 0))
            if request_price <= 0:
                if capability == "embedding":
                    raise EmbeddingPriceNotApprovedError(
                        "The embedding provider probe fallback price must be greater than zero"
                    )
                raise ModelPricingConfigurationError(
                    "Provider probe fallback request price must be greater than zero"
                )
            return {
                "input_price": Decimal("0"),
                "output_price": Decimal("0"),
                "request_price": request_price,
                "billing_mode": "per_request",
                "cost_basis": "conservative_probe_fallback",
                "price_quote_id": None,
                "cache_read_price": None,
                "cache_write_price": None,
            }
        return {
            "input_price": _money(quote.get("input_price", 0)),
            "output_price": _money(quote.get("output_price", 0)),
            "request_price": _money(quote.get("request_price", 0)),
            "billing_mode": str(quote.get("billing_mode") or "per_token"),
            "cost_basis": str(quote.get("cost_basis") or "provider_price"),
            "price_quote_id": uuid.UUID(str(quote["id"])),
            "cache_read_price": _optional_money(quote.get("cache_read_price")),
            "cache_write_price": _optional_money(quote.get("cache_write_price")),
        }
    if capability == "embedding":
        raise EmbeddingConnectionNotConfiguredError(
            "An embedding connection must be configured before external embedding calls"
        )
    input_price, output_price = resolve_model_prices(runtime_settings, provider, model)
    return {
        "input_price": input_price,
        "output_price": output_price,
        "request_price": Decimal("0"),
        "billing_mode": "per_token",
        "cost_basis": "legacy",
        "price_quote_id": None,
        "cache_read_price": None,
        "cache_write_price": None,
    }


def serialized_request_bytes(payload: Any) -> int:
    serialized = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str
    )
    return len(serialized.encode("utf-8"))


def provider_request_fingerprint(
    *,
    workspace_id: uuid.UUID | None,
    user_id: uuid.UUID | None,
    purpose: str,
    provider: str,
    model: str,
    payload: Any,
    max_output_tokens: int,
    pricing: dict[str, Any],
) -> str:
    encoded = json.dumps(
        {
            "workspace_id": workspace_id,
            "user_id": user_id,
            "purpose": purpose,
            "provider": provider,
            "model": model,
            "payload": payload,
            "max_output_tokens": max_output_tokens,
            "price_quote_id": pricing["price_quote_id"],
            "billing_mode": pricing["billing_mode"],
            "input_unit_price": pricing["input_price"],
            "output_unit_price": pricing["output_price"],
            "request_unit_price": pricing["request_price"],
            # Only a quote with cache prices adds them, so fingerprints of
            # routes without cache prices are unchanged.
            **{
                f"{key}_unit_price": pricing[f"{key}_price"]
                for key in ("cache_read", "cache_write")
                if pricing.get(f"{key}_price") is not None
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _reservation_from_entry(
    entry: ModelCostEntry, *, replayed: bool
) -> CostReservation:
    return CostReservation(
        entry_id=entry.id,
        provider_call_id=entry.provider_call_id,
        reservation_id=entry.reservation_id,
        budget_date=entry.budget_date,
        reserved_cost=_money(entry.reserved_cost),
        input_price=_money(entry.input_unit_price),
        output_price=_money(entry.output_unit_price),
        request_price=_money(entry.request_unit_price),
        cache_read_price=_optional_money(entry.cache_read_unit_price),
        cache_write_price=_optional_money(entry.cache_write_unit_price),
        billing_mode=entry.billing_mode,
        cost_basis=entry.cost_basis,
        price_quote_id=entry.price_quote_id,
        request_id=entry.request_id,
        idempotency_key=entry.idempotency_key,
        request_fingerprint=entry.request_fingerprint,
        ledger_status=entry.status,
        replayed=replayed,
    )


def _replay_reservation(
    entry: ModelCostEntry,
    *,
    reservation_id: uuid.UUID,
    request_fingerprint: str,
) -> CostReservation:
    if (
        entry.reservation_id != reservation_id
        or entry.request_fingerprint is None
        or entry.request_fingerprint != request_fingerprint
    ):
        raise ProviderCallIdentityConflict(ProviderCallIdentityConflict.code)
    if entry.status != "reserved":
        raise ProviderCallAlreadySettled(ProviderCallAlreadySettled.code)
    return _reservation_from_entry(entry, replayed=True)


def reservation_input_price(pricing):
    """输入可能按缓存读/写价计费；预留取最大值，结算仍使用实际类别。"""
    return max(pricing['input_price'], pricing.get('cache_read_price') or Decimal('0'),
               pricing.get('cache_write_price') or Decimal('0'))


def estimate_reserved_cost(
    input_bytes: int,
    max_output_tokens: int,
    input_price: Decimal,
    output_price: Decimal,
    *,
    request_price: Decimal = Decimal("0"),
    billing_mode: str = "per_token",
) -> Decimal:
    if billing_mode in {"per_request", "subscription"}:
        return _money(request_price)
    # One token per UTF-8 byte is intentionally conservative for arbitrary input.
    amount = (
        Decimal(max(0, input_bytes)) * input_price
        + Decimal(max(1, max_output_tokens)) * output_price
    ) / MILLION
    return amount.quantize(MONEY_QUANTUM)


def estimate_actual_cost(
    token_in: int,
    token_out: int,
    input_price: Decimal,
    output_price: Decimal,
    *,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_read_price: Decimal | None = None,
    cache_write_price: Decimal | None = None,
) -> Decimal:
    """Cached tokens are part of ``token_in``; each is billed at its own price
    when the quote has one and at the input price otherwise."""

    cache_read = max(0, cache_read_tokens)
    cache_write = max(0, cache_write_tokens)
    uncached = max(0, max(0, token_in) - cache_read - cache_write)
    amount = (
        Decimal(uncached) * input_price
        + Decimal(cache_read) * (input_price if cache_read_price is None else cache_read_price)
        + Decimal(cache_write) * (input_price if cache_write_price is None else cache_write_price)
        + Decimal(max(0, token_out)) * output_price
    ) / MILLION
    return amount.quantize(MONEY_QUANTUM)


async def _lock_bucket(db: AsyncSession, bucket_date: date) -> ModelCostBucket:
    await db.execute(
        pg_insert(ModelCostBucket)
        .values(budget_date=bucket_date, spent_cost=0, reserved_cost=0)
        .on_conflict_do_nothing(index_elements=[ModelCostBucket.budget_date])
    )
    bucket = await db.scalar(
        select(ModelCostBucket)
        .where(ModelCostBucket.budget_date == bucket_date)
        .with_for_update()
    )
    if bucket is None:  # pragma: no cover - database invariant
        raise RuntimeError("Failed to create model cost bucket")
    return bucket


async def _lock_workspace_bucket(db: AsyncSession, workspace_id: uuid.UUID, bucket_date: date) -> WorkspaceCostBucket:
    await db.execute(
        pg_insert(WorkspaceCostBucket)
        .values(id=uuid.uuid4(), workspace_id=workspace_id, budget_date=bucket_date, spent_cost=0, reserved_cost=0)
        .on_conflict_do_nothing(index_elements=[WorkspaceCostBucket.workspace_id, WorkspaceCostBucket.budget_date])
    )
    bucket = await db.scalar(
        select(WorkspaceCostBucket)
        .where(WorkspaceCostBucket.workspace_id == workspace_id, WorkspaceCostBucket.budget_date == bucket_date)
        .with_for_update()
    )
    if bucket is None:  # pragma: no cover
        raise RuntimeError("Workspace cost bucket missing")
    return bucket


async def _user_budget_limit(db: AsyncSession, user_id: uuid.UUID) -> Decimal:
    user = await db.get(User, user_id)
    if user is None:
        raise RuntimeError("cost_attribution_user_not_found")
    override = user.daily_budget_override
    return _money(
        settings.default_user_daily_budget if override is None else override
    )


async def _carry_in_debt(
    db: AsyncSession, user_id: uuid.UUID, bucket_date: date
) -> Decimal:
    previous = await db.scalar(
        select(UserCostBucket)
        .where(
            UserCostBucket.user_id == user_id,
            UserCostBucket.budget_date < bucket_date,
        )
        .order_by(UserCostBucket.budget_date.desc())
        .limit(1)
        .with_for_update()
    )
    if previous is None:
        return Decimal("0")
    # Carry debt forward until a later day actually absorbs it. A user who
    # arrives with $1 debt and spends their full $5 limit again still owes $1;
    # omitting carry_in_debt here would silently reset that overdraft.
    return max(
        Decimal("0"),
        _money(previous.carry_in_debt)
        + _money(previous.spent_cost)
        + _money(previous.reserved_cost)
        - _money(previous.limit_snapshot),
    )


async def _lock_user_bucket(
    db: AsyncSession,
    user_id: uuid.UUID,
    bucket_date: date,
    limit: Decimal,
) -> UserCostBucket:
    existing = await db.scalar(
        select(UserCostBucket)
        .where(
            UserCostBucket.user_id == user_id,
            UserCostBucket.budget_date == bucket_date,
        )
        .with_for_update()
    )
    if existing is not None:
        return existing
    carry = await _carry_in_debt(db, user_id, bucket_date)
    await db.execute(
        pg_insert(UserCostBucket)
        .values(
            user_id=user_id,
            budget_date=bucket_date,
            spent_cost=0,
            reserved_cost=0,
            limit_snapshot=limit,
            carry_in_debt=carry,
        )
        .on_conflict_do_nothing(
            index_elements=[UserCostBucket.user_id, UserCostBucket.budget_date]
        )
    )
    bucket = await db.scalar(
        select(UserCostBucket)
        .where(
            UserCostBucket.user_id == user_id,
            UserCostBucket.budget_date == bucket_date,
        )
        .with_for_update()
    )
    if bucket is None:  # pragma: no cover - database invariant
        raise RuntimeError("User cost bucket missing")
    return bucket


async def _lock_existing_bucket(
    db: AsyncSession, bucket_date: date
) -> ModelCostBucket | None:
    return await db.scalar(
        select(ModelCostBucket)
        .where(ModelCostBucket.budget_date == bucket_date)
        .with_for_update()
    )


async def _expire_locked_bucket(
    db: AsyncSession,
    bucket: ModelCostBucket,
    now: datetime,
) -> None:
    entries = list(
        await db.scalars(
            select(ModelCostEntry)
            .where(
                ModelCostEntry.budget_date == bucket.budget_date,
                ModelCostEntry.status == "reserved",
                ModelCostEntry.expires_at <= now,
            )
            .with_for_update()
        )
    )
    for entry in entries:
        charge = _money(entry.reserved_cost)
        bucket.reserved_cost = max(Decimal("0"), _money(bucket.reserved_cost) - charge)
        bucket.spent_cost = _money(bucket.spent_cost) + charge
        entry.actual_cost = charge
        entry.status = "charged"
        entry.settled_at = now
        entry.charge_reason = "reservation_expired"
        if entry.workspace_id is not None:
            workspace_bucket = await _lock_workspace_bucket(
                db, entry.workspace_id, bucket.budget_date
            )
            workspace_bucket.reserved_cost = max(
                Decimal("0"), _money(workspace_bucket.reserved_cost) - charge
            )
            workspace_bucket.spent_cost = _money(workspace_bucket.spent_cost) + charge
        if entry.user_id is not None:
            user_limit = await _user_budget_limit(db, entry.user_id)
            user_bucket = await _lock_user_bucket(
                db, entry.user_id, bucket.budget_date, user_limit
            )
            user_bucket.reserved_cost = max(
                Decimal("0"), _money(user_bucket.reserved_cost) - charge
            )
            user_bucket.spent_cost = _money(user_bucket.spent_cost) + charge


async def expire_stale_reservations(
    *,
    bucket_date: date | None = None,
    now: datetime | None = None,
    session_factory: Callable[[], Any] = _default_session_factory,
) -> None:
    effective_now = now or datetime.now(timezone.utc)
    async with session_factory() as db:
        async with db.begin():
            if bucket_date is None:
                target_dates = sorted(
                    set(
                        await db.scalars(
                            select(ModelCostEntry.budget_date)
                            .where(
                                ModelCostEntry.status == "reserved",
                                ModelCostEntry.expires_at <= effective_now,
                            )
                            .distinct()
                        )
                    )
                )
            else:
                target_dates = [bucket_date]

            # Every ledger path locks bucket before entry. Sorting dates also gives
            # concurrent global sweeps a deterministic multi-bucket lock order.
            for target_date in target_dates:
                bucket = await _lock_existing_bucket(db, target_date)
                if bucket is not None:
                    await _expire_locked_bucket(db, bucket, effective_now)


async def reserve_model_cost(
    *,
    runtime_settings: dict[str, Any],
    purpose: str,
    provider: str,
    model: str,
    payload: Any,
    max_output_tokens: int,
    provider_call_id: uuid.UUID | None = None,
    reservation_id: uuid.UUID | None = None,
    request_id: str | None = None,
    idempotency_key: str | None = None,
    now: datetime | None = None,
    session_factory: Callable[[], Any] = _default_session_factory,
) -> CostReservation:
    effective_now = now or datetime.now(timezone.utc)
    resolved_provider_call_id = provider_call_id or uuid.uuid4()
    resolved_reservation_id = reservation_id or uuid.uuid4()
    bucket_date = shanghai_budget_date(effective_now)
    limit = _money(_runtime_float(runtime_settings, "max_daily_model_cost"))
    pricing = resolve_runtime_pricing(runtime_settings, provider, model, purpose)
    input_price = pricing["input_price"]
    output_price = pricing["output_price"]
    input_bytes = serialized_request_bytes(payload)
    attribution = current_cost_attribution()
    if runtime_settings.get("workspace_id") and attribution.workspace_id is None:
        # A governed request must never silently fall back to the global
        # ledger; callers must establish workspace attribution first.
        raise RuntimeError("workspace_cost_attribution_required")
    request_fingerprint = provider_request_fingerprint(
        workspace_id=attribution.workspace_id,
        user_id=attribution.user_id,
        purpose=purpose,
        provider=provider,
        model=model,
        payload=payload,
        max_output_tokens=max_output_tokens,
        pricing=pricing,
    )
    requested = estimate_reserved_cost(
        input_bytes,
        max_output_tokens,
        reservation_input_price(pricing),
        output_price,
        request_price=pricing["request_price"],
        billing_mode=pricing["billing_mode"],
    )

    # Sweep all dates, not only today's bucket. A reservation that crossed Beijing
    # midnight must be conservatively charged on the next budget interaction.
    await expire_stale_reservations(now=effective_now, session_factory=session_factory)

    try:
        async with session_factory() as db:
            async with db.begin():
                existing = await db.scalar(
                    select(ModelCostEntry)
                    .where(ModelCostEntry.provider_call_id == resolved_provider_call_id)
                    .with_for_update()
                )
                if existing is not None:
                    return _replay_reservation(
                        existing,
                        reservation_id=resolved_reservation_id,
                        request_fingerprint=request_fingerprint,
                    )
                if isinstance(db, AsyncSession):
                    from app.services.acceptance_budget_service import guard_acceptance_budget
                    await guard_acceptance_budget(db, attribution.workspace_id, requested)
                bucket = await _lock_bucket(db, bucket_date)
                await _expire_locked_bucket(db, bucket, effective_now)
                spent = _money(bucket.spent_cost)
                reserved = _money(bucket.reserved_cost)
                if limit > 0 and spent + reserved + requested > limit:
                    observe_budget_circuit("global")
                    raise ModelBudgetExceededError(
                        budget_date=bucket_date,
                        limit=limit,
                        spent=spent,
                        reserved=reserved,
                        requested=requested,
                    )
                if attribution.workspace_id is not None:
                    workspace_bucket = await _lock_workspace_bucket(
                        db, attribution.workspace_id, bucket_date
                    )
                    workspace_limit = _money(
                        _runtime_float(runtime_settings, "workspace_daily_budget")
                    )
                    hard_percent = Decimal(
                        str(
                            _runtime_float(
                                runtime_settings,
                                "workspace_hard_threshold_percent",
                                120,
                            )
                        )
                    ) / Decimal("100")
                    policy = await db.scalar(
                        select(WorkspaceAiPolicy).where(
                            WorkspaceAiPolicy.workspace_id == attribution.workspace_id
                        )
                    )
                    override_active = bool(
                        policy is not None
                        and policy.override_until is not None
                        and policy.override_until > effective_now
                    )
                    if (
                        workspace_limit > 0
                        and not override_active
                        and _money(workspace_bucket.spent_cost)
                        + _money(workspace_bucket.reserved_cost)
                        + requested
                        > workspace_limit * hard_percent
                    ):
                        observe_budget_circuit("workspace")
                        raise WorkspaceBudgetExceededError(
                            budget_date=bucket_date,
                            limit=workspace_limit * hard_percent,
                            spent=_money(workspace_bucket.spent_cost),
                            reserved=_money(workspace_bucket.reserved_cost),
                            requested=requested,
                        )
                    workspace_bucket.reserved_cost = (
                        _money(workspace_bucket.reserved_cost) + requested
                    )
                if attribution.user_id is not None:
                    configured_user_limit = await _user_budget_limit(
                        db, attribution.user_id
                    )
                    user_bucket = await _lock_user_bucket(
                        db,
                        attribution.user_id,
                        bucket_date,
                        configured_user_limit,
                    )
                    # An admin override starts on the next Beijing day once a
                    # bucket exists, avoiding a mid-day retroactive cap change.
                    user_limit = _money(user_bucket.limit_snapshot)
                    user_spent = _money(user_bucket.spent_cost)
                    user_reserved = _money(user_bucket.reserved_cost)
                    carry_in_debt = _money(user_bucket.carry_in_debt)
                    normal_ceiling = max(Decimal("0"), user_limit - carry_in_debt)
                    overdraft_percent = max(
                        Decimal("0"),
                        Decimal(str(settings.user_budget_overdraft_percent)),
                    ) / Decimal("100")
                    overdraft_ceiling = max(
                        Decimal("0"),
                        user_limit * (Decimal("1") + overdraft_percent)
                        - carry_in_debt,
                    )
                    ceiling = (
                        overdraft_ceiling
                        if attribution.allow_user_budget_overdraft
                        else normal_ceiling
                    )
                    if (
                        user_limit <= 0
                        or user_spent + user_reserved + requested > ceiling
                    ):
                        observe_budget_circuit("user")
                        error_type = (
                            UserBudgetOverdraftExceededError
                            if attribution.allow_user_budget_overdraft
                            else UserBudgetExceededError
                        )
                        raise error_type(
                            budget_date=bucket_date,
                            limit=ceiling,
                            spent=user_spent,
                            reserved=user_reserved,
                            requested=requested,
                        )
                    user_bucket.reserved_cost = user_reserved + requested
                capability = _purpose_capability(purpose, runtime_settings)
                connection_id = _runtime_connection_id(
                    runtime_settings, capability
                )
                entry = ModelCostEntry(
                    provider_call_id=resolved_provider_call_id,
                    reservation_id=resolved_reservation_id,
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    budget_date=bucket_date,
                    purpose=purpose,
                    provider=provider,
                    model=model,
                    input_bytes=input_bytes,
                    max_output_tokens=max_output_tokens,
                    reserved_cost=requested,
                    actual_cost=Decimal("0"),
                    status="reserved",
                    expires_at=effective_now + RESERVATION_TTL,
                    workspace_id=attribution.workspace_id,
                    user_id=attribution.user_id,
                    conversation_id=attribution.conversation_id,
                    agent_run_id=attribution.agent_run_id,
                    provider_connection_id=(
                        uuid.UUID(str(connection_id)) if connection_id else None
                    ),
                    price_quote_id=pricing["price_quote_id"],
                    currency="USD",
                    billing_mode=pricing["billing_mode"],
                    cost_basis=pricing["cost_basis"],
                    input_unit_price=input_price,
                    output_unit_price=output_price,
                    request_unit_price=pricing["request_price"],
                    cache_read_unit_price=pricing.get("cache_read_price"),
                    cache_write_unit_price=pricing.get("cache_write_price"),
                )
                db.add(entry)
                bucket.reserved_cost = reserved + requested
                await db.flush()
    except IntegrityError:
        # A concurrent retry may win the provider_call_id unique constraint.
        # The losing transaction, including all bucket increments, is rolled back
        # before the original reservation is reloaded.
        async with session_factory() as db:
            existing = await db.scalar(
                select(ModelCostEntry).where(
                    ModelCostEntry.provider_call_id == resolved_provider_call_id
                )
            )
        if existing is None:
            raise
        return _replay_reservation(
            existing,
            reservation_id=resolved_reservation_id,
            request_fingerprint=request_fingerprint,
        )

    return CostReservation(
        entry_id=entry.id,
        provider_call_id=resolved_provider_call_id,
        reservation_id=resolved_reservation_id,
        budget_date=bucket_date,
        reserved_cost=requested,
        input_price=input_price,
        output_price=output_price,
        request_price=pricing["request_price"],
        billing_mode=pricing["billing_mode"],
        cost_basis=pricing["cost_basis"],
        price_quote_id=pricing["price_quote_id"],
        request_id=request_id,
        idempotency_key=idempotency_key,
        request_fingerprint=request_fingerprint,
        cache_read_price=pricing.get("cache_read_price"),
        cache_write_price=pricing.get("cache_write_price"),
    )


async def settle_model_cost(
    reservation: CostReservation,
    *,
    token_in: int | None = None,
    token_out: int | None = None,
    cache_read_tokens: int | None = None,
    cache_write_tokens: int | None = None,
    charge_full: bool = False,
    unbilled: bool = False,
    reason: str | None = None,
    now: datetime | None = None,
    session_factory: Callable[[], Any] = _default_session_factory,
) -> Decimal | None:
    """Settle a reservation. ``unbilled`` records a call that provably did no
    billable work at zero, whatever the route's billing mode (a per-request
    route must not be charged its request price for a refused call)."""

    effective_now = now or datetime.now(timezone.utc)
    async with session_factory() as db:
        async with db.begin():
            bucket = await _lock_existing_bucket(db, reservation.budget_date)
            if bucket is None:  # pragma: no cover - protected by FK
                raise RuntimeError("Model cost bucket missing during settlement")
            entry = await db.scalar(
                select(ModelCostEntry)
                .where(ModelCostEntry.id == reservation.entry_id)
                .with_for_update()
            )
            if entry is None or entry.status != "reserved":
                return None

            has_usage = token_in is not None and token_out is not None
            if unbilled and not charge_full:
                actual = Decimal("0")
                status = "settled"
            elif charge_full or not has_usage:
                actual = _money(entry.reserved_cost)
                status = "charged"
                reason = reason or ("missing_usage" if not has_usage else "full_charge")
            else:
                actual = (
                    _money(reservation.request_price)
                    if reservation.billing_mode in {"per_request", "subscription"}
                    else estimate_actual_cost(
                        token_in,
                        token_out,
                        reservation.input_price,
                        reservation.output_price,
                        cache_read_tokens=cache_read_tokens or 0,
                        cache_write_tokens=cache_write_tokens or 0,
                        cache_read_price=reservation.cache_read_price,
                        cache_write_price=reservation.cache_write_price,
                    )
                )
                status = "settled"

            reserved = _money(entry.reserved_cost)
            bucket.reserved_cost = max(
                Decimal("0"), _money(bucket.reserved_cost) - reserved
            )
            bucket.spent_cost = _money(bucket.spent_cost) + actual
            if entry.workspace_id is not None:
                workspace_bucket = await _lock_workspace_bucket(db, entry.workspace_id, reservation.budget_date)
                workspace_bucket.reserved_cost = max(Decimal("0"), _money(workspace_bucket.reserved_cost) - reserved)
                workspace_bucket.spent_cost = _money(workspace_bucket.spent_cost) + actual
            if entry.user_id is not None:
                user_limit = await _user_budget_limit(db, entry.user_id)
                user_bucket = await _lock_user_bucket(
                    db, entry.user_id, reservation.budget_date, user_limit
                )
                user_bucket.reserved_cost = max(
                    Decimal("0"), _money(user_bucket.reserved_cost) - reserved
                )
                user_bucket.spent_cost = _money(user_bucket.spent_cost) + actual
            entry.actual_cost = actual
            entry.token_in = token_in
            entry.token_out = token_out
            if has_usage:
                entry.token_cache_read = cache_read_tokens
                entry.token_cache_write = cache_write_tokens
            entry.status = status
            entry.settled_at = effective_now
            entry.charge_reason = reason
            return actual


async def get_budget_snapshot(db: AsyncSession, limit: float) -> dict[str, Any]:
    bucket_date = shanghai_budget_date()
    spent = Decimal("0")
    reserved = Decimal("0")

    # Test doubles used by settings tests intentionally expose only scalar(). Real
    # AsyncSession instances get the ledger snapshot and stale-reservation reconciliation.
    if isinstance(db, AsyncSession):
        await expire_stale_reservations()
        bucket = await db.get(ModelCostBucket, bucket_date)
        if bucket is not None:
            spent = _money(bucket.spent_cost)
            reserved = _money(bucket.reserved_cost)

    maximum = _money(max(0.0, float(limit)))
    remaining = max(Decimal("0"), maximum - spent - reserved)
    return {
        "budget_date": bucket_date.isoformat(),
        "daily_model_cost_spent": float(spent),
        "daily_model_cost_reserved": float(reserved),
        "daily_model_cost_remaining": float(remaining),
    }


async def get_user_budget_snapshot(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return the caller-safe view of their own daily budget."""

    effective_now = now or datetime.now(timezone.utc)
    bucket_date = shanghai_budget_date(effective_now)
    if isinstance(db, AsyncSession):
        await expire_stale_reservations(now=effective_now)
    configured_limit = await _user_budget_limit(db, user_id)
    bucket = await db.get(UserCostBucket, (user_id, bucket_date))
    limit = (
        _money(bucket.limit_snapshot)
        if bucket is not None
        else configured_limit
    )
    spent = _money(bucket.spent_cost) if bucket is not None else Decimal("0")
    reserved = _money(bucket.reserved_cost) if bucket is not None else Decimal("0")
    debt = _money(bucket.carry_in_debt) if bucket is not None else Decimal("0")
    available_limit = max(Decimal("0"), limit - debt)
    used = spent + reserved
    ratio = float(used / available_limit) if available_limit > 0 else 1.0
    if limit <= 0:
        state = "paused"
    elif used >= available_limit:
        state = "exhausted"
    elif ratio >= 0.8:
        state = "warning"
    else:
        state = "available"
    current_shanghai = effective_now.astimezone(SHANGHAI)
    reset_at = datetime.combine(
        current_shanghai.date() + timedelta(days=1),
        datetime.min.time(),
        tzinfo=SHANGHAI,
    )
    return {
        "budget_date": bucket_date.isoformat(),
        "limit": float(limit),
        "spent": float(spent),
        "reserved": float(reserved),
        "carry_in_debt": float(debt),
        "remaining": float(max(Decimal("0"), available_limit - used)),
        "ratio": ratio,
        "state": state,
        "reset_at": reset_at,
    }


async def preflight_user_budget(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    allow_overdraft: bool = False,
    now: datetime | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> None:
    """Fail before durable work without leaking a row lock into the caller.

    Production callers pass a request session, but the bucket lock is acquired in
    a short, owned transaction. Lightweight test adapters keep the old direct
    path so focused unit tests do not need a real database engine.
    Callers finish their read phase first; this helper never commits or rolls
    back the supplied session or makes its pending writes durable.
    """

    effective_now = now or datetime.now(timezone.utc)
    if isinstance(db, AsyncSession):
        factory = session_factory or _default_session_factory
        await expire_stale_reservations(now=effective_now, session_factory=factory)
        async with factory() as budget_db:
            async with budget_db.begin():
                await _preflight_user_budget_in_transaction(
                    budget_db,
                    user_id,
                    allow_overdraft=allow_overdraft,
                    now=effective_now,
                )
        return
    await _preflight_user_budget_in_transaction(
        db,
        user_id,
        allow_overdraft=allow_overdraft,
        now=effective_now,
    )


async def _preflight_user_budget_in_transaction(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    allow_overdraft: bool,
    now: datetime,
) -> None:
    """Check a user bucket while the caller owns the enclosing short transaction."""

    bucket_date = shanghai_budget_date(now)
    configured_limit = await _user_budget_limit(db, user_id)
    bucket = await _lock_user_bucket(db, user_id, bucket_date, configured_limit)
    limit = _money(bucket.limit_snapshot)
    spent = _money(bucket.spent_cost)
    reserved = _money(bucket.reserved_cost)
    debt = _money(bucket.carry_in_debt)
    normal_ceiling = max(Decimal("0"), limit - debt)
    overdraft = max(
        Decimal("0"), Decimal(str(settings.user_budget_overdraft_percent))
    ) / Decimal("100")
    ceiling = (
        max(Decimal("0"), limit * (Decimal("1") + overdraft) - debt)
        if allow_overdraft
        else normal_ceiling
    )
    if limit <= 0 or spent + reserved >= ceiling:
        error_type = UserBudgetOverdraftExceededError if allow_overdraft else UserBudgetExceededError
        observe_budget_circuit("user", reason=error_type.code)
        raise error_type(
            budget_date=bucket_date,
            limit=ceiling,
            spent=spent,
            reserved=reserved,
            requested=Decimal("0"),
        )


async def _settle_result(
    reservation: CostReservation,
    result: LLMResult,
    *,
    session_factory: Callable[[], Any],
) -> None:
    has_usage = result.token_in > 0 or result.token_out > 0
    actual = await settle_model_cost(
        reservation,
        token_in=result.token_in if has_usage else None,
        token_out=result.token_out if has_usage else None,
        cache_read_tokens=result.cache_read_tokens if has_usage else None,
        cache_write_tokens=result.cache_write_tokens if has_usage else None,
        charge_full=not has_usage,
        reason=None if has_usage else "missing_usage",
        session_factory=session_factory,
    )
    if actual is not None:
        result.cost = float(actual)


async def _charge_after_failure(
    reservation: CostReservation,
    reason: str,
    *,
    session_factory: Callable[[], Any],
) -> None:
    try:
        await settle_model_cost(
            reservation,
            charge_full=True,
            reason=reason,
            session_factory=session_factory,
        )
    except Exception:  # noqa: BLE001 - never hide the original provider exception
        logger.exception("Failed to settle model budget reservation %s", reservation.entry_id)


class BudgetedLLM:
    def __init__(
        self,
        delegate: LLMProvider,
        *,
        runtime_settings: dict[str, Any],
        provider: str,
        model: str,
        purpose: str,
        max_output_tokens: int | None = None,
        session_factory: Callable[[], Any] = _default_session_factory,
        gateway: ProviderGateway = provider_gateway,
    ) -> None:
        self.delegate = delegate
        self.runtime_settings = runtime_settings
        self.provider = provider
        self.model = model
        self.purpose = purpose
        self.max_output_tokens = output_token_cap(
            runtime_settings, purpose, max_output_tokens
        )
        self.session_factory = session_factory
        self.gateway = gateway

    async def _reserve(self, payload: Any) -> CostReservation:
        return await self.gateway.reserve(
            context=ProviderCallContext.current(purpose=self.purpose),
            runtime_settings=self.runtime_settings,
            provider=self.provider,
            model=self.model,
            payload=payload,
            max_output_tokens=self.max_output_tokens,
            session_factory=self.session_factory,
        )

    async def generate(self, messages: list[dict], **kwargs: Any) -> LLMResult:
        return await self.gateway.generate(
            self.delegate,
            context=ProviderCallContext.current(purpose=self.purpose),
            runtime_settings=self.runtime_settings,
            provider=self.provider,
            model=self.model,
            messages=messages,
            max_output_tokens=self.max_output_tokens,
            session_factory=self.session_factory,
            options=kwargs,
        )

    async def stream(self, messages: list[dict], **kwargs: Any) -> AsyncIterator[str]:
        stream = self.gateway.stream(
            self.delegate,
            context=ProviderCallContext.current(purpose=self.purpose),
            runtime_settings=self.runtime_settings,
            provider=self.provider,
            model=self.model,
            messages=messages,
            max_output_tokens=self.max_output_tokens,
            session_factory=self.session_factory,
            options=kwargs,
        )
        async with aclosing(stream):
            async for delta in stream:
                yield delta


class BudgetedVision:
    def __init__(
        self,
        delegate: VisionProvider,
        *,
        runtime_settings: dict[str, Any],
        provider: str,
        model: str,
        purpose: str = "vision",
        session_factory: Callable[[], Any] = _default_session_factory,
        gateway: ProviderGateway = provider_gateway,
    ) -> None:
        self.delegate = delegate
        self.runtime_settings = runtime_settings
        self.provider = provider
        self.model = model
        self.purpose = purpose
        self.max_output_tokens = output_token_cap(runtime_settings, purpose)
        self.session_factory = session_factory
        self.gateway = gateway

    async def describe_image(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        payload = {
            "filename": filename,
            "image_base64": base64.b64encode(image_bytes).decode("ascii"),
        }
        return await self.gateway.invoke(
            lambda: self.delegate.describe_image(image_bytes, filename=filename),
            context=ProviderCallContext.current(purpose=self.purpose),
            runtime_settings=self.runtime_settings,
            provider=self.provider,
            model=self.model,
            payload=payload,
            max_output_tokens=self.max_output_tokens,
            session_factory=self.session_factory,
            result_usage=lambda result: (
                (result.token_in, result.token_out)
                if result.token_in > 0 or result.token_out > 0
                else (None, None)
            ),
        )


def _reported_call_usage(usage: CallUsage) -> tuple[int | None, int | None]:
    # Without a provider report the reservation is charged in full.
    return (usage.token_in, usage.token_out) if usage.reported else (None, None)


class BudgetedEmbedding:
    """Embedding ledger wrapper, settled on the usage the provider reports.

    The provider protocol returns only vectors; the usage arrives through
    ``report_call_usage``. A provider that reports none is charged the full,
    conservative reservation.
    """

    def __init__(
        self,
        delegate: EmbeddingProvider,
        *,
        runtime_settings: dict[str, Any],
        provider: str,
        model: str,
        session_factory: Callable[[], Any] = _default_session_factory,
        gateway: ProviderGateway = provider_gateway,
    ) -> None:
        self.delegate = delegate
        self.runtime_settings = runtime_settings
        self.provider = provider
        self.model = model
        self.session_factory = session_factory
        self.gateway = gateway

    async def embed(self, texts: list[str]) -> list[list[float]]:
        with collect_call_usage() as usage:
            return await self.gateway.invoke(
                lambda: self.delegate.embed(texts),
                context=ProviderCallContext.current(purpose="embedding"),
                runtime_settings=self.runtime_settings,
                provider=self.provider,
                model=self.model,
                payload={"input": texts},
                max_output_tokens=1,
                session_factory=self.session_factory,
                result_usage=lambda _vectors: _reported_call_usage(usage),
            )


class BudgetedReranker:
    """Reranking ledger wrapper with the same attribution and settlement contract."""

    def __init__(
        self,
        delegate: RerankProvider,
        *,
        runtime_settings: dict[str, Any],
        provider: str,
        model: str,
        session_factory: Callable[[], Any] = _default_session_factory,
        gateway: ProviderGateway = provider_gateway,
    ) -> None:
        self.delegate = delegate
        self.runtime_settings = runtime_settings
        self.provider = provider
        self.model = model
        self.session_factory = session_factory
        self.gateway = gateway

    async def rerank(self, query: str, docs: list[str]) -> list[float]:
        from app.providers.openai_compatible import dashscope_rerank_endpoint

        # DashScope bills query tokens once for every candidate document.
        # Preserve the actual wire payload separately; the reservation must
        # conservatively include all billed repetitions, not just one query.
        native = dashscope_rerank_endpoint(
            str(self.runtime_settings.get("rerank_base_url") or settings.rerank_base_url),
            self.model,
        )
        payload = (
            {"documents": [{"query": query, "document": doc} for doc in docs]}
            if native else {"query": query, "documents": docs}
        )
        with collect_call_usage() as usage:
            return await self.gateway.invoke(
                lambda: self.delegate.rerank(query, docs),
                context=ProviderCallContext.current(purpose="rerank"),
                runtime_settings=self.runtime_settings,
                provider=self.provider,
                model=self.model,
                payload=payload,
                max_output_tokens=1,
                session_factory=self.session_factory,
                result_usage=lambda _scores: _reported_call_usage(usage),
            )


class BudgetedOcr:
    def __init__(
        self,
        delegate: OcrProvider,
        *,
        runtime_settings: dict[str, Any],
        provider: str,
        model: str,
        purpose: str = "ocr",
        session_factory: Callable[[], Any] = _default_session_factory,
        gateway: ProviderGateway = provider_gateway,
    ) -> None:
        self.delegate = delegate
        self.runtime_settings = runtime_settings
        self.provider = provider
        self.model = model
        self.purpose = purpose
        self.max_output_tokens = output_token_cap(runtime_settings, purpose)
        self.session_factory = session_factory
        self.gateway = gateway

    async def extract_text(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        payload = {
            "filename": filename,
            "image_base64": base64.b64encode(image_bytes).decode("ascii"),
        }
        return await self.gateway.invoke(
            lambda: self.delegate.extract_text(image_bytes, filename=filename),
            context=ProviderCallContext.current(purpose=self.purpose),
            runtime_settings=self.runtime_settings,
            provider=self.provider,
            model=self.model,
            payload=payload,
            max_output_tokens=self.max_output_tokens,
            session_factory=self.session_factory,
            result_usage=lambda result: (
                (result.token_in, result.token_out)
                if result.token_in > 0 or result.token_out > 0
                else (None, None)
            ),
        )
