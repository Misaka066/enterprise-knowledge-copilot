"""Workspace AI policy module: validation, persistence and runtime selection."""

import uuid
from datetime import datetime, time, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.workspace import WorkspaceAiPolicy, WorkspaceCostBucket
from app.observability.budget import (
    ModelPricingConfigurationError,
    SHANGHAI,
    shanghai_budget_date,
)
from app.providers.dialect import runtime_provider_for_kind
from app.schemas.workspace import WorkspaceAiPolicyUpdate
from app.services.audit_service import record_audit_log
from app.services.model_price_service import attach_approved_quote
from app.services.provider_connection_service import (
    ProviderConnectionConfigurationError,
    ProviderCredentialError,
    provider_configuration_error_detail,
    require_ready_provider_connection,
    resolve_connection_runtime,
)


class WorkspacePolicyError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


async def get_workspace_policy(
    db: AsyncSession, workspace_id: uuid.UUID
) -> WorkspaceAiPolicy:
    policy = await db.scalar(
        select(WorkspaceAiPolicy).where(WorkspaceAiPolicy.workspace_id == workspace_id)
    )
    if policy is None:
        policy = WorkspaceAiPolicy(workspace_id=workspace_id)
        db.add(policy)
        await db.flush()
    return policy


def _is_override_active(policy: WorkspaceAiPolicy, now: datetime) -> bool:
    return bool(policy.override_until and policy.override_until > now)


def public_budget_state(budget_state: dict[str, Any]) -> dict[str, str]:
    """Expose only the state needed by the workbench, never policy internals."""

    return {"state": str(budget_state.get("state") or "unknown")}


async def resolve_workspace_runtime_settings(
    db: AsyncSession, workspace_id: uuid.UUID, base: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    policy = await get_workspace_policy(db, workspace_id)
    bucket = await db.scalar(
        select(WorkspaceCostBucket).where(
            WorkspaceCostBucket.workspace_id == workspace_id,
            WorkspaceCostBucket.budget_date == shanghai_budget_date(),
        )
    )
    spent = Decimal(str(bucket.spent_cost if bucket else 0))
    reserved = Decimal(str(bucket.reserved_cost if bucket else 0))
    budget = Decimal(str(policy.daily_budget or 0))
    usage_percent = float((spent + reserved) / budget * 100) if budget > 0 else 0.0
    override = _is_override_active(policy, datetime.now(timezone.utc))
    state = "primary"
    fallback_model = str(policy.fallback_model or "").strip()
    if budget > 0 and usage_percent >= policy.hard_threshold_percent and not override:
        state = "circuit_open"
    elif budget > 0 and usage_percent >= policy.soft_threshold_percent and not override:
        state = "fallback" if fallback_model else "fallback_unavailable"

    runtime = {**base, "workspace_id": str(workspace_id), "workspace_budget_state": state}
    runtime["workspace_daily_budget"] = float(budget)
    runtime["workspace_hard_threshold_percent"] = policy.hard_threshold_percent
    if policy.max_prompt_tokens > 0:
        runtime["max_prompt_tokens"] = policy.max_prompt_tokens
    runtime["llm_max_output_tokens"] = min(
        16384,
        max(256, int(policy.max_output_tokens or base.get("llm_max_output_tokens", 4096))),
    )

    if state == "fallback":
        selected_connection_id = policy.fallback_connection_id
        selected_model = fallback_model
        selected_legacy_provider = policy.fallback_provider
    else:
        selected_model = str(policy.primary_model or "").strip()
        # Older rows may contain a connection without its required model. Keep
        # the workspace usable through the global runtime until an admin fixes it.
        selected_connection_id = policy.primary_connection_id if selected_model else None
        selected_legacy_provider = policy.primary_provider

    if selected_connection_id:
        connection = await require_ready_provider_connection(
            db, selected_connection_id, "llm"
        )
        runtime.update(resolve_connection_runtime(connection, "llm"))
        runtime["llm_model"] = selected_model
        await attach_approved_quote(
            db,
            runtime,
            connection_id=selected_connection_id,
            model=selected_model,
            capability="llm",
        )
    elif selected_model:
        runtime["llm_provider"] = selected_legacy_provider or base.get("llm_provider")
        runtime["llm_model"] = selected_model

    # Keep an ordered standby chain available to the Provider wrapper even while
    # the budget policy selects primary. Workspace-level fallback (if configured)
    # takes priority, followed by platform-level fallback routes, deduplicated
    # against the active primary route. This runtime-only object is never returned
    # through an API response and may contain environment-resolved credentials.
    runtime.pop("llm_fallback", None)
    runtime.pop("llm_fallbacks", None)
    active_sig = (
        str(runtime.get("llm_connection_id") or ""),
        str(runtime.get("llm_provider") or ""),
        str(runtime.get("llm_base_url") or ""),
        str(runtime.get("llm_model") or "").strip(),
    )
    fallback_chain: list[dict[str, Any]] = []
    seen_fallback_sigs: set[tuple[str, str, str, str]] = {active_sig}

    def _append_fallback(candidate: dict[str, Any] | None) -> None:
        if not isinstance(candidate, dict):
            return
        cand_model = str(candidate.get("llm_model") or "").strip()
        cand_provider = str(candidate.get("llm_provider") or "").strip()
        if not cand_model or not cand_provider:
            return
        sig = (
            str(candidate.get("llm_connection_id") or ""),
            cand_provider,
            str(candidate.get("llm_base_url") or ""),
            cand_model,
        )
        if sig in seen_fallback_sigs:
            return
        seen_fallback_sigs.add(sig)
        fallback_chain.append(candidate)

    if state != "fallback" and fallback_model:
        fallback_runtime: dict[str, Any] | None = None
        if policy.fallback_connection_id is not None:
            try:
                fallback_connection = await require_ready_provider_connection(
                    db, policy.fallback_connection_id, "llm"
                )
                fallback_runtime = {
                    **resolve_connection_runtime(fallback_connection, "llm"),
                    "llm_model": fallback_model,
                }
                # Keep the standby route's approved quote beside its own
                # connection metadata. Provider metering resolves prices from
                # this runtime object, so a fallback attempt can never inherit
                # the primary model's quote.
                await attach_approved_quote(
                    db,
                    fallback_runtime,
                    connection_id=policy.fallback_connection_id,
                    model=fallback_model,
                    capability="llm",
                )
            except (ProviderConnectionConfigurationError, ProviderCredentialError):
                # Primary remains usable. The admin-facing health endpoint and
                # metrics expose a missing standby rather than failing a request.
                fallback_runtime = None
        elif policy.fallback_provider:
            fallback_runtime = {
                "llm_provider": policy.fallback_provider,
                "llm_model": fallback_model,
                "llm_base_url": base.get("llm_base_url", ""),
                "llm_api_key": base.get("llm_api_key", ""),
            }
        _append_fallback(fallback_runtime)

    # Inherit platform-level standby routes after any workspace-specific standby.
    base_fallbacks = base.get("llm_fallbacks")
    if isinstance(base_fallbacks, list):
        for candidate in base_fallbacks:
            _append_fallback(candidate)
    elif isinstance(base.get("llm_fallback"), dict):
        _append_fallback(base.get("llm_fallback"))

    if fallback_chain:
        runtime["llm_fallbacks"] = fallback_chain
        runtime["llm_fallback"] = fallback_chain[0]

    return runtime, {
        "state": state,
        "usage_percent": usage_percent,
        "daily_budget": float(budget),
        "spent": float(spent),
        "reserved": float(reserved),
        "connection_id": str(selected_connection_id) if selected_connection_id else None,
        "model": runtime.get("llm_model"),
        "fallback_configured": bool(fallback_chain),
    }


def _policy_error(exc: Exception) -> WorkspacePolicyError:
    if isinstance(exc, ProviderConnectionConfigurationError):
        detail = provider_configuration_error_detail(exc)
        return WorkspacePolicyError(detail["code"], detail["message"])
    if isinstance(exc, ModelPricingConfigurationError):
        return WorkspacePolicyError(exc.code, str(exc))
    raise TypeError("unsupported workspace policy error")


async def update_workspace_ai_policy(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    payload: WorkspaceAiPolicyUpdate,
    actor_id: uuid.UUID,
) -> WorkspaceAiPolicy:
    from app.services import settings_service

    policy = await get_workspace_policy(db, workspace_id)
    raw_values = payload.model_dump(exclude_unset=True)
    values = {
        key: value
        for key, value in raw_values.items()
        if value is not None or key.endswith("_connection_id")
    }
    if values.get("hard_threshold_percent", policy.hard_threshold_percent) <= values.get(
        "soft_threshold_percent", policy.soft_threshold_percent
    ):
        raise WorkspacePolicyError(
            "threshold_order_invalid", "熔断阈值必须高于降级阈值。"
        )

    next_budget = float(values.get("daily_budget", policy.daily_budget) or 0)
    next_primary = str(values.get("primary_model", policy.primary_model) or "").strip()
    next_fallback = str(values.get("fallback_model", policy.fallback_model) or "").strip()
    effective_connection_ids = {
        slot: values.get(
            f"{slot}_connection_id",
            getattr(policy, f"{slot}_connection_id", None),
        )
        for slot in ("primary", "fallback")
    }
    for slot, model in (("primary", next_primary), ("fallback", next_fallback)):
        if effective_connection_ids[slot] is not None and not model:
            label = "日常" if slot == "primary" else "备用"
            raise WorkspacePolicyError(
                "workspace_connection_model_required",
                f"配置{label}连接时必须同时配置{label}模型。",
            )

    connections: dict[str, Any] = {}
    for slot in ("primary", "fallback"):
        key = f"{slot}_connection_id"
        connection_id = effective_connection_ids[slot]
        if connection_id is None or (key not in values and next_budget <= 0):
            continue
        try:
            connections[slot] = await require_ready_provider_connection(
                db, connection_id, "llm"
            )
        except ProviderConnectionConfigurationError as exc:
            raise _policy_error(exc) from exc

    if next_budget > 0 and (not next_primary or not next_fallback):
        raise WorkspacePolicyError(
            "budget_models_required",
            "启用预算保护时必须配置日常模型和备用模型。",
        )

    if next_budget > 0:
        try:
            pricing_settings = await settings_service.get_effective_settings(db)
            settings_service.validate_budget_pricing(
                pricing_settings,
                enabled=True,
                capabilities=("embedding", "rerank"),
            )
        except (ProviderConnectionConfigurationError, ModelPricingConfigurationError) as exc:
            raise _policy_error(exc) from exc

        for slot, model in (("primary", next_primary), ("fallback", next_fallback)):
            connection = connections.get(slot)
            connection_id = values.get(
                f"{slot}_connection_id", getattr(policy, f"{slot}_connection_id", None)
            )
            if connection is not None:
                provider = runtime_provider_for_kind(connection.kind, "llm")
                await attach_approved_quote(
                    db,
                    pricing_settings,
                    connection_id=connection_id,
                    model=model,
                    capability="llm",
                )
            else:
                provider = str(
                    values.get(f"{slot}_provider", getattr(policy, f"{slot}_provider", ""))
                    or pricing_settings.get("llm_provider")
                    or ""
                )
            try:
                settings_service.validate_workspace_model_pricing(
                    pricing_settings,
                    provider=provider,
                    model=model,
                    connection_id=connection_id if connection is not None else None,
                )
            except ModelPricingConfigurationError as exc:
                raise _policy_error(exc) from exc

    for key, value in values.items():
        setattr(policy, key, value)
    await record_audit_log(
        db,
        actor_id=actor_id,
        action="workspace.ai_policy_updated",
        resource_type="workspace",
        resource_id=workspace_id,
        metadata={"fields": sorted(values)},
        commit=False,
    )
    from app.models.knowledge_base import KnowledgeBase
    from app.services.evaluation_platform_service import record_evaluation_event
    for kb in await db.scalars(select(KnowledgeBase).where(KnowledgeBase.workspace_id==workspace_id)):
        await record_evaluation_event(db,kb.id,"configuration",str(uuid.uuid4()),{"fields":sorted(values)})
    await db.commit()
    return policy


async def validate_enabled_workspace_budget_pricing(
    db: AsyncSession, values: dict[str, Any]
) -> None:
    from app.services import settings_service

    policies = list(
        await db.scalars(
            select(WorkspaceAiPolicy).where(WorkspaceAiPolicy.daily_budget > 0)
        )
    )
    if not policies:
        return
    settings_service.validate_budget_pricing(
        values,
        enabled=True,
        capabilities=("embedding", "rerank"),
    )
    connections: dict[uuid.UUID, Any] = {}
    for policy in policies:
        for slot in ("primary", "fallback"):
            connection_id = getattr(policy, f"{slot}_connection_id")
            if connection_id is not None:
                connection = connections.get(connection_id)
                if connection is None:
                    connection = await require_ready_provider_connection(
                        db, connection_id, "llm"
                    )
                    connections[connection_id] = connection
                provider = runtime_provider_for_kind(connection.kind, "llm")
                await attach_approved_quote(
                    db,
                    values,
                    connection_id=connection_id,
                    model=str(getattr(policy, f"{slot}_model", "") or ""),
                    capability="llm",
                )
            else:
                provider = str(
                    getattr(policy, f"{slot}_provider", "")
                    or values.get("llm_provider")
                    or ""
                )
            settings_service.validate_workspace_model_pricing(
                values,
                provider=provider,
                model=str(getattr(policy, f"{slot}_model", "") or ""),
                connection_id=connection_id,
            )


async def create_workspace_budget_override(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    actor_id: uuid.UUID,
    reason: str,
) -> WorkspaceAiPolicy:
    policy = await get_workspace_policy(db, workspace_id)
    policy.override_until = end_of_shanghai_day()
    policy.override_reason = reason
    await record_audit_log(
        db,
        actor_id=actor_id,
        action="workspace.budget_override",
        resource_type="workspace",
        resource_id=workspace_id,
        metadata={"reason": reason},
        commit=False,
    )
    await db.commit()
    return policy


def end_of_shanghai_day() -> datetime:
    today = datetime.now(SHANGHAI).date()
    return datetime.combine(today, time.max, tzinfo=SHANGHAI).astimezone(timezone.utc)
