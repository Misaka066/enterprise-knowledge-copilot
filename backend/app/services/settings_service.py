"""全局 settings 服务。"""
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.ingestion.redaction import normalize_allowlist
from app.models.setting import AppSetting
from app.observability.budget import get_budget_snapshot, resolve_runtime_pricing
from app.retrieval.fusion import FUSION_METHODS
from app.retrieval.neighbors import NEIGHBOR_EXPANSION_MAX
from app.retrieval.segmentation import FTS_INDEX_MODES
from app.schemas.settings import SettingsUpdate
from app.providers.dialect import runtime_provider_for_kind
from app.services.provider_connection_service import (
    ProviderConnectionConfigurationError,
    ProviderCredentialError,
    require_ready_provider_connection,
    resolve_connection_runtime,
)
from app.services.model_price_service import attach_approved_quote
from app.services.workspace_ai_policy import validate_enabled_workspace_budget_pricing

GLOBAL_SETTINGS_KEY = "global"
SECRET_SETTING_KEYS = frozenset(
    {"llm_api_key", "router_api_key", "embedding_api_key", "rerank_api_key"}
)


def default_settings() -> dict[str, Any]:
    """Return only values that are safe to persist in ``app_settings``."""

    return {
        "llm_provider": settings.llm_provider,
        "llm_base_url": settings.llm_base_url,
        "llm_model": settings.llm_model,
        "llm_max_output_tokens": settings.llm_max_output_tokens,
        "llm_connection_id": None,
        "llm_fallback_routes": [],
        "llm_pricing_mode": settings.llm_pricing_mode,
        "llm_input_cost_per_million": settings.llm_input_cost_per_million,
        "llm_output_cost_per_million": settings.llm_output_cost_per_million,
        "router_provider": settings.router_provider,
        "router_base_url": settings.router_base_url,
        "router_model": settings.router_model,
        "embedding_provider": settings.embedding_provider,
        "embedding_base_url": settings.embedding_base_url,
        "embedding_model": settings.embedding_model,
        "embedding_connection_id": None,
        "embedding_dim": settings.embedding_dim,
        "vector_top_k": settings.vector_top_k,
        "keyword_top_k": settings.keyword_top_k,
        "rrf_k": settings.rrf_k,
        "fusion_method": settings.fusion_method,
        "fusion_vector_alpha": settings.fusion_vector_alpha,
        "fts_index_mode": settings.fts_index_mode,
        "keyword_search_mode": settings.keyword_search_mode,
        "keyword_section_weight": settings.keyword_section_weight,
        "keyword_doc_weight": settings.keyword_doc_weight,
        "embedding_context_mode": settings.embedding_context_mode,
        "enable_lexical_anchor_expansion": settings.enable_lexical_anchor_expansion,
        "verifier_model": settings.verifier_model,
        "numbered_steps_complete": settings.numbered_steps_complete,
        "verifier_checks_conditions": settings.verifier_checks_conditions,
        "rerank_top_k": settings.rerank_top_k,
        "rerank_pool_size": settings.rerank_pool_size,
        "rerank_input": settings.rerank_input,
        "rerank_fusion_mode": settings.rerank_fusion_mode,
        "rerank_provider": settings.rerank_provider,
        "rerank_base_url": settings.rerank_base_url,
        "rerank_model": settings.rerank_model,
        "rerank_connection_id": None,
        "rerank_fallback_routes": [],
        "enable_query_rewrite": settings.enable_query_rewrite,
        "enable_verifier": settings.enable_verifier,
        "enable_llm_contextualizer": settings.enable_llm_contextualizer,
        "enable_agentic": settings.enable_agentic,
        "enable_graphrag": settings.enable_graphrag,
        "graph_auto_build": settings.graph_auto_build,
        "enable_regenerate": settings.enable_regenerate,
        "parser_profile": settings.parser_profile,
        "vision_provider": settings.vision_provider,
        "ocr_provider": settings.ocr_provider,
        "vision_connection_id": None,
        "ocr_connection_id": None,
        "enable_vision_fallback": settings.enable_vision_fallback,
        "max_vision_calls_per_document": settings.max_vision_calls_per_document,
        "max_generation_context_chunks": settings.max_generation_context_chunks,
        "neighbor_expansion_chunks": settings.neighbor_expansion_chunks,
        "max_daily_model_cost": settings.max_daily_model_cost,
        "assistant_entry_mode": "auto",
        "redaction_allowlist": normalize_allowlist(None),
    }


def _with_runtime_secrets(values: dict[str, Any]) -> dict[str, Any]:
    """Inject secrets last so database values can never override the environment."""

    return {
        **values,
        "llm_api_key": settings.llm_api_key,
        "router_api_key": settings.router_api_key,
        "embedding_api_key": settings.embedding_api_key,
        "rerank_api_key": settings.rerank_api_key,
        "agent_planner_timeout_seconds": settings.agent_planner_timeout_seconds,
        "agent_knowledge_timeout_seconds": settings.agent_knowledge_timeout_seconds,
    }


def _to_out(values: dict[str, Any], budget: dict[str, Any]) -> dict[str, Any]:
    return {
        "llm_provider": values["llm_provider"],
        "llm_base_url": values["llm_base_url"],
        "llm_api_key_set": bool(settings.llm_api_key),
        "llm_model": values["llm_model"],
        "llm_max_output_tokens": values["llm_max_output_tokens"],
        "llm_connection_id": values["llm_connection_id"],
        "llm_fallback_routes": values["llm_fallback_routes"],
        "llm_pricing_mode": values["llm_pricing_mode"],
        "llm_input_cost_per_million": values["llm_input_cost_per_million"],
        "llm_output_cost_per_million": values["llm_output_cost_per_million"],
        "router_provider": values["router_provider"],
        "router_base_url": values["router_base_url"],
        "router_api_key_set": bool(settings.router_api_key),
        "router_model": values["router_model"],
        "embedding_provider": values["embedding_provider"],
        "embedding_base_url": values["embedding_base_url"],
        "embedding_api_key_set": bool(settings.embedding_api_key),
        "embedding_model": values["embedding_model"],
        "embedding_connection_id": values["embedding_connection_id"],
        "embedding_dim": values["embedding_dim"],
        "vector_top_k": values["vector_top_k"],
        "keyword_top_k": values["keyword_top_k"],
        "rrf_k": values["rrf_k"],
        "fusion_method": values["fusion_method"],
        "fusion_vector_alpha": values["fusion_vector_alpha"],
        "fts_index_mode": values["fts_index_mode"],
        "keyword_search_mode": values["keyword_search_mode"],
        "keyword_section_weight": values["keyword_section_weight"],
        "keyword_doc_weight": values["keyword_doc_weight"],
        "embedding_context_mode": values["embedding_context_mode"],
        "enable_lexical_anchor_expansion": values["enable_lexical_anchor_expansion"],
        "verifier_model": values["verifier_model"],
        "numbered_steps_complete": values["numbered_steps_complete"],
        "verifier_checks_conditions": values["verifier_checks_conditions"],
        "rerank_top_k": values["rerank_top_k"],
        "rerank_pool_size": values["rerank_pool_size"],
        "rerank_input": values["rerank_input"],
        "rerank_fusion_mode": values["rerank_fusion_mode"],
        "rerank_provider": values["rerank_provider"],
        "rerank_base_url": values["rerank_base_url"],
        "rerank_api_key_set": bool(settings.rerank_api_key),
        "rerank_model": values["rerank_model"],
        "rerank_connection_id": values["rerank_connection_id"],
        "rerank_fallback_routes": values["rerank_fallback_routes"],
        "enable_query_rewrite": values["enable_query_rewrite"],
        "enable_verifier": values["enable_verifier"],
        "enable_llm_contextualizer": values["enable_llm_contextualizer"],
        "enable_agentic": values["enable_agentic"],
        "enable_graphrag": values["enable_graphrag"],
        "graph_auto_build": values["graph_auto_build"],
        "enable_regenerate": values["enable_regenerate"],
        "parser_profile": values["parser_profile"],
        "vision_provider": values["vision_provider"],
        "ocr_provider": values["ocr_provider"],
        "vision_connection_id": values["vision_connection_id"],
        "ocr_connection_id": values["ocr_connection_id"],
        "enable_vision_fallback": values["enable_vision_fallback"],
        "max_vision_calls_per_document": values["max_vision_calls_per_document"],
        "max_generation_context_chunks": values["max_generation_context_chunks"],
        "neighbor_expansion_chunks": values["neighbor_expansion_chunks"],
        "max_daily_model_cost": values["max_daily_model_cost"],
        "assistant_entry_mode": values["assistant_entry_mode"],
        "redaction_allowlist": values["redaction_allowlist"],
        **budget,
    }


def _normalize_fallback_routes(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        conn_raw = item.get("connection_id")
        model = str(item.get("model") or "").strip()
        if not conn_raw or not model:
            continue
        try:
            conn_id = str(uuid.UUID(str(conn_raw)))
        except (AttributeError, TypeError, ValueError):
            continue
        key = (conn_id, model)
        if key in seen:
            continue
        seen.add(key)
        result.append({"connection_id": conn_id, "model": model})
        if len(result) >= 5:
            break
    return result


def _normalize(values: dict[str, Any]) -> dict[str, Any]:
    normalized = default_settings()
    persisted = {
        key: value
        for key, value in values.items()
        if key in normalized and key not in SECRET_SETTING_KEYS
    }
    normalized.update(persisted)
    normalized["llm_model"] = str(normalized.get("llm_model") or "").strip()
    normalized["router_provider"] = str(normalized.get("router_provider") or "").strip()
    if normalized["router_provider"] not in {"", "dev", "openai", "ollama"}:
        normalized["router_provider"] = settings.router_provider
    normalized["router_base_url"] = str(normalized.get("router_base_url") or "").strip()
    normalized["router_model"] = str(normalized.get("router_model") or "").strip()
    normalized["verifier_model"] = str(normalized.get("verifier_model") or "").strip()
    for key in (
        "embedding_dim",
        "vector_top_k",
        "keyword_top_k",
        "rrf_k",
        "rerank_top_k",
        "max_vision_calls_per_document",
        "max_generation_context_chunks",
        "llm_max_output_tokens",
    ):
        normalized[key] = max(1, int(normalized[key]))
    normalized["llm_max_output_tokens"] = min(
        16384, max(256, int(normalized["llm_max_output_tokens"]))
    )
    normalized["neighbor_expansion_chunks"] = min(
        NEIGHBOR_EXPANSION_MAX, max(0, int(normalized.get("neighbor_expansion_chunks") or 0))
    )
    for key in (
        "llm_connection_id",
        "embedding_connection_id",
        "rerank_connection_id",
        "vision_connection_id",
        "ocr_connection_id",
    ):
        normalized[key] = str(normalized[key]) if normalized.get(key) else None
    normalized["llm_fallback_routes"] = _normalize_fallback_routes(
        normalized.get("llm_fallback_routes")
    )
    normalized["rerank_fallback_routes"] = _normalize_fallback_routes(
        normalized.get("rerank_fallback_routes")
    )
    normalized["max_daily_model_cost"] = max(0.0, float(normalized["max_daily_model_cost"]))
    normalized["llm_input_cost_per_million"] = max(
        0.0, float(normalized["llm_input_cost_per_million"])
    )
    normalized["llm_output_cost_per_million"] = max(
        0.0, float(normalized["llm_output_cost_per_million"])
    )
    if normalized["llm_pricing_mode"] not in {"catalog", "custom"}:
        normalized["llm_pricing_mode"] = settings.llm_pricing_mode
    normalized["redaction_allowlist"] = normalize_allowlist(
        normalized.get("redaction_allowlist"), strict=False
    )
    if normalized["assistant_entry_mode"] not in {"auto", "explicit"}:
        normalized["assistant_entry_mode"] = "auto"
    if normalized["parser_profile"] not in {
        "auto",
        "fast",
        "balanced",
        "high_accuracy",
        "mineru_pipeline",
        "mineru_vlm",
    }:
        normalized["parser_profile"] = settings.parser_profile
    raw_pool_size = normalized.get("rerank_pool_size")
    normalized["rerank_pool_size"] = min(
        100,
        max(0, int(settings.rerank_pool_size if raw_pool_size is None else raw_pool_size)),
    )
    if normalized["rerank_input"] not in {"content", "heading_content"}:
        normalized["rerank_input"] = settings.rerank_input
    if normalized["rerank_fusion_mode"] not in {"replace", "rrf_blend"}:
        normalized["rerank_fusion_mode"] = settings.rerank_fusion_mode
    if normalized["fusion_method"] not in FUSION_METHODS:
        normalized["fusion_method"] = settings.fusion_method
    try:
        alpha = float(normalized["fusion_vector_alpha"])
    except (TypeError, ValueError):
        alpha = settings.fusion_vector_alpha
    normalized["fusion_vector_alpha"] = min(1.0, max(0.0, alpha))
    if normalized["fts_index_mode"] not in FTS_INDEX_MODES:
        normalized["fts_index_mode"] = settings.fts_index_mode
    if normalized["keyword_search_mode"] not in {"legacy_ts_rank", "bm25_section"}:
        normalized["keyword_search_mode"] = settings.keyword_search_mode
    try:
        section_weight = float(normalized["keyword_section_weight"])
    except (TypeError, ValueError):
        section_weight = settings.keyword_section_weight
    normalized["keyword_section_weight"] = min(0.8, max(0.0, section_weight))
    try:
        doc_weight = float(normalized["keyword_doc_weight"])
    except (TypeError, ValueError):
        doc_weight = settings.keyword_doc_weight
    normalized["keyword_doc_weight"] = min(0.3, max(0.0, doc_weight))
    if normalized["embedding_context_mode"] not in {"legacy_excerpt", "clean_heading"}:
        normalized["embedding_context_mode"] = settings.embedding_context_mode
    normalized["enable_lexical_anchor_expansion"] = bool(
        normalized.get(
            "enable_lexical_anchor_expansion",
            settings.enable_lexical_anchor_expansion,
        )
    )
    if normalized["rerank_provider"] not in {"none", "dev", "api", "cohere", "openai", "local_bge"}:
        normalized["rerank_provider"] = settings.rerank_provider
    if normalized["vision_provider"] not in {"dev", "openai", "api"}:
        normalized["vision_provider"] = settings.vision_provider
    if normalized["ocr_provider"] not in {"dev", "openai", "api"}:
        normalized["ocr_provider"] = settings.ocr_provider
    return normalized


def validate_budget_pricing(
    values: dict[str, Any],
    *,
    enabled: bool | None = None,
    capabilities: tuple[str, ...] = ("llm", "embedding", "rerank", "vision", "ocr"),
) -> None:
    if enabled is None:
        enabled = float(values.get("max_daily_model_cost") or 0) > 0
    if not enabled:
        return
    for capability in capabilities:
        provider = str(values.get(f"{capability}_provider") or "")
        if provider in {"dev", "ollama", "none"}:
            continue
        model_key = (
            "llm_model"
            if capability in {"llm", "vision", "ocr"}
            else f"{capability}_model"
        )
        resolve_runtime_pricing(
            values,
            provider,
            str(values.get(model_key) or ""),
            capability,
        )


def validate_workspace_model_pricing(
    values: dict[str, Any], *, provider: str, model: str, connection_id: uuid.UUID | None = None
) -> None:
    runtime = {**values, "llm_provider": provider, "llm_model": model}
    if connection_id is not None:
        runtime["llm_connection_id"] = str(connection_id)
        runtime["provider_connection_id"] = str(connection_id)
    validate_budget_pricing(
        runtime,
        enabled=True,
        capabilities=("llm", "vision", "ocr"),
    )


async def _get_stored_settings(db: AsyncSession) -> tuple[AppSetting | None, dict[str, Any]]:
    row = await db.scalar(select(AppSetting).where(AppSetting.key == GLOBAL_SETTINGS_KEY))
    if row is None:
        return None, default_settings()
    return row, _normalize(row.value or {})


async def get_effective_settings(db: AsyncSession) -> dict[str, Any]:
    row, values = await _get_stored_settings(db)
    runtime = _with_runtime_secrets(values)
    for capability in ("llm", "embedding", "rerank", "vision", "ocr"):
        connection_id = values.get(f"{capability}_connection_id")
        if not connection_id:
            continue
        try:
            parsed_connection_id = uuid.UUID(str(connection_id))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ProviderConnectionConfigurationError(
                "provider_connection_not_found", capability
            ) from exc
        connection = await require_ready_provider_connection(
            db, parsed_connection_id, capability
        )
        runtime.update(resolve_connection_runtime(connection, capability))
        model_key = (
            "llm_model"
            if capability in {"llm", "vision", "ocr"}
            else f"{capability}_model"
        )
        await attach_approved_quote(
            db,
            runtime,
            connection_id=parsed_connection_id,
            model=str(values.get(model_key) or ""),
            capability=capability,
        )
        if capability == "llm" and values.get("verifier_model"):
            # The verifier's own model bills at its own approved quote.
            await attach_approved_quote(
                db,
                runtime,
                connection_id=parsed_connection_id,
                model=str(values["verifier_model"]),
                capability="llm",
            )
        if (
            capability == "llm"
            and values.get("router_model")
            and not values.get("router_provider")
            and not values.get("router_base_url")
        ):
            await attach_approved_quote(
                db,
                runtime,
                connection_id=parsed_connection_id,
                model=str(values["router_model"]),
                capability="llm",
            )
    for capability, routes_key, runtime_list_key in (
        ("llm", "llm_fallback_routes", "llm_fallbacks"),
        ("rerank", "rerank_fallback_routes", "rerank_fallbacks"),
    ):
        resolved_fallbacks: list[dict[str, Any]] = []
        primary_sig = (
            str(runtime.get(f"{capability}_connection_id") or ""),
            str(runtime.get(f"{capability}_model") or "").strip(),
        )
        seen_sigs: set[tuple[str, str]] = {primary_sig}
        for entry in values.get(routes_key) or []:
            conn_str = str(entry.get("connection_id") or "")
            model_name = str(entry.get("model") or "").strip()
            if not conn_str or not model_name:
                continue
            sig = (conn_str, model_name)
            if sig in seen_sigs:
                continue
            try:
                parsed_id = uuid.UUID(conn_str)
                fb_conn = await require_ready_provider_connection(db, parsed_id, capability)
                fb_runtime = {
                    **resolve_connection_runtime(fb_conn, capability),
                    f"{capability}_model": model_name,
                }
                await attach_approved_quote(
                    db,
                    fb_runtime,
                    connection_id=parsed_id,
                    model=model_name,
                    capability=capability,
                )
            except (
                AttributeError,
                TypeError,
                ValueError,
                ProviderConnectionConfigurationError,
                ProviderCredentialError,
            ):
                # Standby route failure never blocks the primary route.
                continue
            seen_sigs.add(sig)
            resolved_fallbacks.append(fb_runtime)
        if resolved_fallbacks:
            runtime[runtime_list_key] = resolved_fallbacks
            if capability == "llm":
                runtime["llm_fallback"] = resolved_fallbacks[0]
    return runtime


async def get_parser_profile(db: AsyncSession) -> str:
    """The parser profile new uploads record: the admin setting, else the environment.

    Read without the provider-connection checks of ``get_effective_settings``
    so an unready model connection never blocks an upload.
    """

    if not isinstance(db, AsyncSession):
        return settings.parser_profile
    _, values = await _get_stored_settings(db)
    return str(values.get("parser_profile") or settings.parser_profile)


async def get_public_settings(db: AsyncSession) -> dict[str, Any]:
    row, values = await _get_stored_settings(db)
    budget = await get_budget_snapshot(db, float(values["max_daily_model_cost"]))
    return _to_out(values, budget)


async def get_feature_flags(db: AsyncSession) -> dict[str, bool]:
    """Expose UI capability flags without resolving credentials or budget state."""

    _, values = await _get_stored_settings(db)
    return {"enable_graphrag": bool(values["enable_graphrag"])}


async def get_assistant_entry_mode(db: AsyncSession) -> str:
    """Expose the non-sensitive assistant entry presentation setting."""
    _, values = await _get_stored_settings(db)
    return str(values["assistant_entry_mode"])


async def update_settings(db: AsyncSession, payload: SettingsUpdate) -> dict[str, Any]:
    row, current = await _get_stored_settings(db)
    updates = payload.model_dump(exclude_unset=True)
    updates.pop("embedding_dim", None)
    if updates.get("redaction_allowlist") is not None:
        # Raises AllowlistError for the API to report; stored values are canonical.
        updates["redaction_allowlist"] = normalize_allowlist(updates["redaction_allowlist"])
    current.update(
        {
            key: value
            for key, value in updates.items()
            if value is not None or key.endswith("_connection_id")
        }
    )
    normalized = _normalize(current)
    connections = {}
    for capability in ("llm", "embedding", "rerank", "vision", "ocr"):
        connection_id = normalized.get(f"{capability}_connection_id")
        if connection_id:
            connections[capability] = await require_ready_provider_connection(
                db, uuid.UUID(str(connection_id)), capability
            )
    pricing_values = {**normalized}
    for capability, connection in connections.items():
        pricing_values[f"{capability}_provider"] = runtime_provider_for_kind(
            connection.kind, capability
        )
        model_key = (
            "llm_model"
            if capability in {"llm", "vision", "ocr"}
            else f"{capability}_model"
        )
        await attach_approved_quote(
            db,
            pricing_values,
            connection_id=normalized.get(f"{capability}_connection_id"),
            model=str(normalized.get(model_key) or ""),
            capability=capability,
        )
    validate_budget_pricing(pricing_values)
    if normalized["verifier_model"]:
        if "llm" in connections:
            await attach_approved_quote(
                db,
                pricing_values,
                connection_id=normalized.get("llm_connection_id"),
                model=normalized["verifier_model"],
                capability="llm",
            )
        validate_budget_pricing(
            {**pricing_values, "llm_model": normalized["verifier_model"]}, capabilities=("llm",)
        )
    if normalized["router_provider"] or normalized["router_base_url"] or normalized["router_model"]:
        router_provider = normalized["router_provider"]
        router_model = normalized["router_model"]
        if not router_provider and not normalized["router_base_url"] and router_model:
            if "llm" in connections:
                await attach_approved_quote(
                    db,
                    pricing_values,
                    connection_id=normalized.get("llm_connection_id"),
                    model=router_model,
                    capability="llm",
                )
            validate_budget_pricing(
                {**pricing_values, "llm_model": router_model}, capabilities=("llm",)
            )
        elif router_provider not in {"", "dev", "ollama"}:
            validate_budget_pricing(
                {
                    **pricing_values,
                    "llm_provider": router_provider,
                    "llm_model": router_model or pricing_values["llm_model"],
                },
                capabilities=("llm",),
            )
    await validate_enabled_workspace_budget_pricing(db, pricing_values)
    for capability, routes_key in (
        ("llm", "llm_fallback_routes"),
        ("rerank", "rerank_fallback_routes"),
    ):
        for entry in normalized.get(routes_key) or []:
            fb_conn_id = uuid.UUID(str(entry["connection_id"]))
            fb_conn = await require_ready_provider_connection(db, fb_conn_id, capability)
            fb_model = str(entry["model"])
            fb_pricing = {
                **pricing_values,
                f"{capability}_provider": runtime_provider_for_kind(fb_conn.kind, capability),
                f"{capability}_model": fb_model,
                f"{capability}_connection_id": str(fb_conn_id),
            }
            if capability == "llm":
                fb_pricing["provider_connection_id"] = str(fb_conn_id)
            await attach_approved_quote(
                db,
                fb_pricing,
                connection_id=fb_conn_id,
                model=fb_model,
                capability=capability,
            )
            validate_budget_pricing(fb_pricing, capabilities=(capability,))
    persisted = {key: normalized[key] for key in default_settings()}

    if row is None:
        row = AppSetting(key=GLOBAL_SETTINGS_KEY, value=persisted)
        db.add(row)
    else:
        row.value = persisted
    from app.models.knowledge_base import KnowledgeBase
    from app.services.evaluation_platform_service import record_evaluation_event
    for kb in await db.scalars(select(KnowledgeBase).where(KnowledgeBase.status == "active")):
        await record_evaluation_event(db,kb.id,"configuration",str(uuid.uuid4()),{"fields":sorted(updates)})
    budget = await get_budget_snapshot(db, float(normalized["max_daily_model_cost"]))
    return _to_out(normalized, budget)
