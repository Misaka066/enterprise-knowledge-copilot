"""专用真实模型验收的执行前条件；提交和每次执行共用。"""
from decimal import Decimal
import re

from sqlalchemy import select

from app.models.acceptance_budget import WorkspaceAcceptanceBudget
from app.models.model_cost import ModelCostEntry
from app.models.model_price import ModelPriceQuote
from app.models.provider_connection import ProviderConnection
from app.models.workspace import Workspace
from app.services.acceptance_budget_service import CAP_LIMITS, check_entries, budget_snapshot
from app.services.provider_connection_service import resolve_connection_runtime
from app.services.model_price_service import quote_to_runtime, runtime_quote_key


def approved_route(runtime, capability, connections, prices):
    identity = runtime.get(f"{capability}_connection_id")
    connection = next((c for c in connections if str(c.id) == str(identity)), None) if identity else None
    if connection is None:
        return False
    resolved = resolve_connection_runtime(connection, capability)
    if any(runtime.get(f"{capability}_{key}") != resolved.get(f"{capability}_{key}")
           for key in ("provider", "base_url", "api_key")):
        return False
    model = runtime.get(f"{capability}_model")
    quote = next((p for p in prices if p.capability == capability
                  and str(p.provider_connection_id) == str(identity) and p.model == model), None)
    if quote is None:
        return False
    return (runtime.get("approved_price_quotes") or {}).get(
        runtime_quote_key(identity, model, capability)) == quote_to_runtime(quote)


async def validate_acceptance_scope(db, kb, user):
    if not user or not user.is_active or user.is_demo or user.is_evaluation_fixture:
        raise RuntimeError("acceptance_initiator_invalid")
    workspace = await db.get(Workspace, kb.workspace_id)
    if not workspace or workspace.workspace_type != "evaluation":
        raise RuntimeError("acceptance_dedicated_workspace_required")


def require_release_image_digest():
    from app.config import settings
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', settings.release_image_digest):
        raise RuntimeError('acceptance_release_image_digest_required')
    if not re.fullmatch(r'[0-9a-f]{64}', settings.release_source_tree_sha256):
        raise RuntimeError('acceptance_release_source_tree_required')
    return settings.release_image_digest


async def validate_acceptance_runtime(db, kb, user, runtime, purpose='quality'):
    """不调用模型；任何不明费用、无价/漂移路由或失权均阻断。"""
    from app.services.eval_service import independent_judge_runtime, model_family
    from app.services.workspace_service import require_workspace_role, MANAGE_ROLES
    from app.deps import require_kb_permission, require_kb_ai_consume
    from app.observability.budget import resolve_runtime_pricing
    from app.config import settings

    await validate_acceptance_scope(db, kb, user)
    require_release_image_digest()
    if purpose not in CAP_LIMITS:
        raise RuntimeError('acceptance_purpose_invalid')
    if purpose == 'quality' and settings.eval_max_cost_usd <= 0:
        raise RuntimeError("acceptance_eval_cost_limit_required")
    await require_workspace_role(db, kb.workspace_id, user.id,
                                 MANAGE_ROLES if purpose == 'quality' else ('owner', 'admin', 'member', 'viewer'))
    await require_kb_permission(kb.id, user, db, levels=("owner",) if purpose == 'quality' else ('read', 'write', 'owner'))
    await require_kb_ai_consume(kb.id, user, db)
    if str(runtime.get("workspace_id")) != str(kb.workspace_id):
        raise RuntimeError("acceptance_workspace_scope_mismatch")
    if runtime.get("workspace_budget_state") in {"circuit_open", "fallback_unavailable"}:
        raise RuntimeError("acceptance_workspace_consumption_disabled")
    cap = await db.get(WorkspaceAcceptanceBudget, kb.workspace_id)
    if not cap or cap.purpose != purpose or cap.cap_usd > CAP_LIMITS[purpose]:
        raise RuntimeError("acceptance_budget_not_bound")
    rows = list(await db.scalars(select(ModelCostEntry).where(ModelCostEntry.workspace_id == kb.workspace_id)))
    check_entries(rows, Decimal("0"), cap.cap_usd, cap.purpose)
    if purpose == 'quality' and any(row.user_id != user.id for row in rows):
        raise RuntimeError("acceptance_cost_actor_mismatch")
    # A fixed candidate cannot silently switch models; the synthetic Markdown
    # corpus does not need a remote visual parser or graph builder.
    if runtime.get("llm_fallback") or runtime.get("llm_fallbacks") or runtime.get("rerank_fallbacks") or runtime.get("enable_graphrag") or runtime.get("graph_auto_build"):
        raise RuntimeError("acceptance_fixed_route_required")
    if runtime.get("parser_profile") != "fast" or runtime.get("enable_vision_fallback"):
        raise RuntimeError("acceptance_text_parser_required")
    connections = list(await db.scalars(select(ProviderConnection).where(
        ProviderConnection.status == "ready", ProviderConnection.kind != "dev")))
    prices = list(await db.scalars(select(ModelPriceQuote).where(ModelPriceQuote.status == "approved")))
    routes = [(runtime, 'llm'), (runtime, 'embedding')]
    if purpose == 'quality':
        judge = independent_judge_runtime(runtime)
        if model_family(str(judge.get("llm_model") or "")) == model_family(str(runtime.get("llm_model") or "")):
            raise RuntimeError("eval_judge_not_independent")
        routes.append((judge, 'llm'))
    for candidate, capability in routes:
        if not approved_route(candidate, capability, connections, prices):
            raise RuntimeError("acceptance_approved_route_required")
        resolve_runtime_pricing(candidate, candidate[f"{capability}_provider"],
                                candidate[f"{capability}_model"],
                                "embedding" if capability == "embedding" else "eval_generation")
    if runtime.get("rerank_provider") not in {None, "", "none"}:
        if not approved_route(runtime, "rerank", connections, prices):
            raise RuntimeError("acceptance_approved_rerank_required")
    verifier = runtime.get("verifier_model")
    if runtime.get("enable_verifier") and verifier and verifier != runtime.get("llm_model"):
        verifier_runtime = {**runtime, "llm_model": verifier}
        if not approved_route(verifier_runtime, "llm", connections, prices):
            raise RuntimeError("acceptance_approved_verifier_required")
    return {**await budget_snapshot(db, kb.workspace_id), "max_total_usd": str(cap.cap_usd), "ledger_entries": len(rows)}
