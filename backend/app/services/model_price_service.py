"""Provider-aware model pricing with approved, immutable runtime snapshots."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import asyncio
import socket
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.model_price import ModelPriceQuote
from app.models.provider_connection import ProviderConnection
from app.models.setting import AppSetting
from app.models.workspace import WorkspaceAiPolicy
from app.schemas.model_price import ManualModelPriceCreate, ModelPriceSyncOut


class ModelPriceError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _fingerprint(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def runtime_quote_key(connection_id: uuid.UUID | str, model: str, capability: str) -> str:
    return f"{connection_id}:{capability}:{model.strip()}"


def quote_to_runtime(quote: ModelPriceQuote) -> dict[str, Any]:
    return {
        "id": str(quote.id),
        "billing_mode": quote.billing_mode,
        "currency": "USD",
        "cost_basis": quote.cost_basis,
        "input_price": float(quote.input_price_usd or 0),
        "output_price": float(quote.output_price_usd or 0),
        "request_price": float(quote.request_price_usd or 0),
        "cache_read_price": (
            float(quote.cache_read_price_usd) if quote.cache_read_price_usd is not None else None
        ),
        "cache_write_price": (
            float(quote.cache_write_price_usd) if quote.cache_write_price_usd is not None else None
        ),
    }


async def get_approved_quote(
    db: AsyncSession,
    connection_id: uuid.UUID | str,
    model: str,
    capability: str,
) -> ModelPriceQuote | None:
    return await db.scalar(
        select(ModelPriceQuote).where(
            ModelPriceQuote.provider_connection_id == uuid.UUID(str(connection_id)),
            ModelPriceQuote.model == model.strip(),
            ModelPriceQuote.capability == capability,
            ModelPriceQuote.status == "approved",
        )
    )


async def attach_approved_quote(
    db: AsyncSession,
    runtime: dict[str, Any],
    *,
    connection_id: uuid.UUID | str | None,
    model: str,
    capability: str,
) -> None:
    if not connection_id or not model or not hasattr(db, "scalar"):
        return
    quote = await get_approved_quote(db, connection_id, model, capability)
    if quote is None:
        return
    runtime.setdefault("approved_price_quotes", {})[
        runtime_quote_key(connection_id, model, capability)
    ] = quote_to_runtime(quote)


async def list_quotes(
    db: AsyncSession,
    *,
    connection_id: uuid.UUID | None = None,
    model: str | None = None,
    capability: str | None = None,
    status: str | None = None,
) -> list[ModelPriceQuote]:
    stmt = select(ModelPriceQuote)
    if connection_id:
        stmt = stmt.where(ModelPriceQuote.provider_connection_id == connection_id)
    if model:
        stmt = stmt.where(ModelPriceQuote.model == model.strip())
    if capability:
        stmt = stmt.where(ModelPriceQuote.capability == capability)
    if status:
        stmt = stmt.where(ModelPriceQuote.status == status)
    rows = await db.scalars(stmt.order_by(ModelPriceQuote.created_at.desc()))
    return list(rows)


async def create_manual_quote(
    db: AsyncSession, payload: ManualModelPriceCreate
) -> ModelPriceQuote:
    connection = await db.get(ProviderConnection, payload.provider_connection_id)
    if connection is None:
        raise ModelPriceError("provider_connection_not_found", "Provider 连接不存在。")
    if payload.capability not in set(connection.capabilities or []):
        raise ModelPriceError("provider_capability_mismatch", "Provider 连接不支持目标能力。")
    source = {
        "connection_id": str(payload.provider_connection_id),
        "model": payload.model.strip(),
        "capability": payload.capability,
        "billing_mode": payload.billing_mode,
        "currency": payload.source_currency.upper(),
        "input": str(payload.source_input_price),
        "output": str(payload.source_output_price),
        "request": str(payload.source_request_price),
        "ref": payload.source_ref,
        "basis": payload.cost_basis,
        # Added only when given, so quotes without cache prices keep the
        # fingerprints they had before cache prices existed.
        **{
            key: str(value)
            for key, value in (
                ("cache_read", payload.source_cache_read_price),
                ("cache_write", payload.source_cache_write_price),
            )
            if value is not None
        },
    }
    fingerprint = _fingerprint(source)
    existing = await db.scalar(
        select(ModelPriceQuote).where(
            ModelPriceQuote.provider_connection_id == payload.provider_connection_id,
            ModelPriceQuote.model == payload.model.strip(),
            ModelPriceQuote.capability == payload.capability,
            ModelPriceQuote.source_type == "manual",
            ModelPriceQuote.fingerprint == fingerprint,
        )
    )
    if existing is not None:
        return existing
    quote = ModelPriceQuote(
        provider_connection_id=payload.provider_connection_id,
        model=payload.model.strip(),
        capability=payload.capability,
        billing_mode=payload.billing_mode,
        source_type="manual",
        source_ref=payload.source_ref,
        source_currency=payload.source_currency.upper(),
        source_input_price=payload.source_input_price,
        source_output_price=payload.source_output_price,
        source_request_price=payload.source_request_price,
        source_cache_read_price=payload.source_cache_read_price,
        source_cache_write_price=payload.source_cache_write_price,
        cost_basis=payload.cost_basis,
        status="candidate",
        fingerprint=fingerprint,
        source_updated_at=datetime.now(timezone.utc),
        metadata_json={},
    )
    db.add(quote)
    await db.flush()
    return quote


async def approve_quote(
    db: AsyncSession,
    quote: ModelPriceQuote,
    *,
    actor_id: uuid.UUID,
    fx_rate_to_usd: Decimal | None,
) -> ModelPriceQuote:
    await db.scalar(
        select(ProviderConnection.id)
        .where(ProviderConnection.id == quote.provider_connection_id)
        .with_for_update()
    )
    if quote.status not in {"candidate", "approved"}:
        raise ModelPriceError("model_price_quote_invalid", "只有候选价格可以批准。")
    currency = quote.source_currency.upper()
    rate = Decimal("1") if currency == "USD" else fx_rate_to_usd
    if rate is None or rate <= 0:
        raise ModelPriceError(
            "model_price_quote_invalid", "非 USD 价格必须提供有效的 USD 汇率。"
        )
    input_price = (quote.source_input_price * rate) if quote.source_input_price is not None else None
    output_price = (quote.source_output_price * rate) if quote.source_output_price is not None else None
    request_price = (quote.source_request_price * rate) if quote.source_request_price is not None else None
    cache_read_price = (
        quote.source_cache_read_price * rate if quote.source_cache_read_price is not None else None
    )
    cache_write_price = (
        quote.source_cache_write_price * rate if quote.source_cache_write_price is not None else None
    )
    if quote.billing_mode == "per_token":
        if input_price is None or input_price < 0:
            raise ModelPriceError("model_price_quote_invalid", "按 Token 计价缺少输入单价。")
        if quote.capability != "embedding" and output_price is None:
            raise ModelPriceError("model_price_quote_invalid", "生成模型缺少输出单价。")
        output_price = output_price or Decimal("0")
    elif request_price is None or request_price <= 0:
        raise ModelPriceError("model_price_quote_invalid", "请求或订阅计价缺少影子请求价。")

    current = await db.scalar(
        select(ModelPriceQuote).where(
            ModelPriceQuote.provider_connection_id == quote.provider_connection_id,
            ModelPriceQuote.model == quote.model,
            ModelPriceQuote.capability == quote.capability,
            ModelPriceQuote.status == "approved",
            ModelPriceQuote.id != quote.id,
        )
    )
    if current is not None:
        current.status = "superseded"
        # PostgreSQL enforces the partial unique index per statement. Flush the
        # old active quote first so ORM update ordering cannot transiently leave
        # two approved rows for the same connection/model/capability.
        await db.flush()
    quote.fx_rate_to_usd = rate
    quote.input_price_usd = input_price
    quote.output_price_usd = output_price
    quote.request_price_usd = request_price
    quote.cache_read_price_usd = cache_read_price if quote.billing_mode == "per_token" else None
    quote.cache_write_price_usd = cache_write_price if quote.billing_mode == "per_token" else None
    quote.status = "approved"
    quote.approved_by = actor_id
    quote.approved_at = datetime.now(timezone.utc)
    await db.flush()
    return quote


async def reject_quote(db: AsyncSession, quote: ModelPriceQuote) -> ModelPriceQuote:
    if quote.status == "approved":
        raise ModelPriceError("model_price_quote_invalid", "生效价格不能直接拒绝，请批准替代价格。")
    quote.status = "rejected"
    await db.flush()
    return quote


def _validate_public_catalog_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ModelPriceError("price_catalog_unavailable", "价格目录必须使用 HTTPS。")
    if parsed.hostname.lower() in {"localhost", "localhost.localdomain"}:
        raise ModelPriceError("price_catalog_unavailable", "价格目录不能指向本机。")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return
    if not address.is_global:
        raise ModelPriceError("price_catalog_unavailable", "价格目录不能指向私网地址。")


async def _validate_resolved_catalog_host(url: str) -> None:
    hostname = urlparse(url).hostname
    if not hostname:
        raise ModelPriceError("price_catalog_unavailable", "价格目录地址无效。")
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, hostname, 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ModelPriceError("price_catalog_unavailable", "价格目录域名无法解析。") from exc
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise ModelPriceError("price_catalog_unavailable", "价格目录解析到私网地址。")


async def _fetch_models_dev(client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    url = settings.price_catalog_models_dev_url
    _validate_public_catalog_url(url)
    await _validate_resolved_catalog_host(url)
    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=10.0, follow_redirects=False)
    try:
        async with http_client.stream("GET", url, headers={"Accept": "application/json"}) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").lower()
            if content_type and "json" not in content_type:
                raise ModelPriceError("price_catalog_unavailable", "价格目录未返回 JSON。")
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > settings.price_catalog_max_bytes:
                    raise ModelPriceError("price_catalog_unavailable", "价格目录响应过大。")
                chunks.append(chunk)
        data = json.loads(b"".join(chunks))
        if not isinstance(data, dict):
            raise ValueError("catalog must be an object")
        return data
    except ModelPriceError:
        raise
    except (httpx.HTTPError, json.JSONDecodeError, ValueError) as exc:
        raise ModelPriceError("price_catalog_unavailable", "无法读取公开价格目录。") from exc
    finally:
        if owns_client:
            await http_client.aclose()


async def _configured_models(db: AsyncSession) -> dict[uuid.UUID, set[tuple[str, str]]]:
    result: dict[uuid.UUID, set[tuple[str, str]]] = {}
    global_row = await db.scalar(select(AppSetting).where(AppSetting.key == "global"))
    values = global_row.value if global_row else {}
    for capability, model_key in (
        ("llm", "llm_model"),
        ("embedding", "embedding_model"),
        ("rerank", "rerank_model"),
    ):
        connection_id = values.get(f"{capability}_connection_id")
        model = str(values.get(model_key) or "").strip()
        if connection_id and model:
            result.setdefault(uuid.UUID(str(connection_id)), set()).add((capability, model))
    policies = await db.scalars(select(WorkspaceAiPolicy))
    for policy in policies:
        for connection_id, model in (
            (policy.primary_connection_id, policy.primary_model),
            (policy.fallback_connection_id, policy.fallback_model),
        ):
            if connection_id and model:
                result.setdefault(connection_id, set()).add(("llm", model.strip()))
    return result


async def sync_models_dev_candidates(
    db: AsyncSession, *, client: httpx.AsyncClient | None = None
) -> ModelPriceSyncOut:
    if isinstance(db, AsyncSession):
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 714150016})
    catalog = await _fetch_models_dev(client)
    configured = await _configured_models(db)
    created = 0
    unchanged = 0
    checked = 0
    observed_at = datetime.now(timezone.utc)
    for connection_id, models in configured.items():
        connection = await db.get(ProviderConnection, connection_id)
        if connection is None or not connection.catalog_provider_id:
            continue
        provider_data = catalog.get(connection.catalog_provider_id)
        if not isinstance(provider_data, dict):
            continue
        remote_models = provider_data.get("models") or {}
        checked += 1
        for capability, model in models:
            model_data = remote_models.get(model)
            cost = model_data.get("cost") if isinstance(model_data, dict) else None
            if not isinstance(cost, dict) or cost.get("input") is None:
                continue
            payload = {
                "provider": connection.catalog_provider_id,
                "model": model,
                "capability": capability,
                "input": cost.get("input"),
                "output": cost.get("output", 0),
                **{
                    key: cost[key]
                    for key in ("cache_read", "cache_write")
                    if cost.get(key) is not None
                },
            }
            fingerprint = _fingerprint(payload)
            existing = await db.scalar(
                select(ModelPriceQuote).where(
                    ModelPriceQuote.provider_connection_id == connection_id,
                    ModelPriceQuote.model == model,
                    ModelPriceQuote.capability == capability,
                    ModelPriceQuote.source_type == "models_dev",
                    ModelPriceQuote.fingerprint == fingerprint,
                )
            )
            if existing:
                existing.source_updated_at = observed_at
                unchanged += 1
                continue
            db.add(
                ModelPriceQuote(
                    provider_connection_id=connection_id,
                    model=model,
                    capability=capability,
                    billing_mode="per_token",
                    source_type="models_dev",
                    source_ref=settings.price_catalog_models_dev_url,
                    source_currency="USD",
                    source_input_price=_decimal(cost.get("input")),
                    source_output_price=_decimal(cost.get("output", 0)),
                    source_cache_read_price=_decimal(cost.get("cache_read")),
                    source_cache_write_price=_decimal(cost.get("cache_write")),
                    cost_basis="provider_price",
                    status="candidate",
                    fingerprint=fingerprint,
                    source_updated_at=observed_at,
                    metadata_json={"catalog_provider_id": connection.catalog_provider_id},
                )
            )
            created += 1
    await db.flush()
    return ModelPriceSyncOut(
        source="models.dev",
        checked_connections=checked,
        created_candidates=created,
        unchanged_candidates=unchanged,
    )
