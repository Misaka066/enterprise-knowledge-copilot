import uuid

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import api_error
from app.db import get_db
from app.deps import AuthContext, ensure_demo_capability, get_auth_context, require_kb_ai_consume
from app.models.knowledge_base import KnowledgeBase
from app.observability.budget import (
    ModelBudgetExceededError,
    ModelPricingConfigurationError,
    UserBudgetExceededError,
    preflight_user_budget,
)
from app.observability.cost_context import (
    CostAttribution,
    reset_cost_attribution,
    set_cost_attribution,
)
from app.providers.base import ProviderInvalidResponseError, ProviderRequestNotSentError
from app.providers.resilience import ProviderCircuitOpenError, ProviderUnavailableError
from app.retrieval.pipeline import retrieve
from app.schemas.retrieval import CandidateOut, RetrievalDebugRequest
from app.services.settings_service import get_effective_settings
from app.services.provider_connection_service import (
    ProviderConnectionConfigurationError,
    ProviderCredentialError,
    provider_configuration_error_detail,
)
from app.services.workspace_ai_policy import resolve_workspace_runtime_settings

router = APIRouter()

_EMBEDDING_CONFIGURATION_MESSAGES = {
    "embedding_connection_not_configured": (
        "请先前往管理员设置配置并启用 Embedding Provider 连接。"
    ),
    "embedding_price_not_approved": (
        "请先在价格管理中为当前 Embedding 连接和模型批准价格。"
    ),
    "embedding_model_unavailable": (
        "当前 Embedding 模型与已批准价格不匹配，请在 Provider 连接与设置中选择可用模型。"
    ),
}


def _pricing_configuration_error(exc: ModelPricingConfigurationError) -> HTTPException:
    return api_error(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        exc.code,
        _EMBEDDING_CONFIGURATION_MESSAGES.get(
            exc.code,
            "模型价格配置不完整，请联系管理员检查 Provider 与价格设置。",
        ),
    )


def _provider_configuration_error(
    exc: ProviderConnectionConfigurationError,
) -> HTTPException:
    if exc.capability == "embedding":
        code = (
            "embedding_model_unavailable"
            if exc.code == "provider_capability_mismatch"
            else "embedding_connection_not_configured"
        )
        return api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            code,
            _EMBEDDING_CONFIGURATION_MESSAGES[code],
        )
    detail = provider_configuration_error_detail(exc)
    return api_error(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail["code"],
        detail["message"],
    )


def _provider_credential_error(exc: ProviderCredentialError) -> HTTPException:
    if exc.capability == "embedding":
        code = "embedding_connection_not_configured"
        return api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            code,
            _EMBEDDING_CONFIGURATION_MESSAGES[code],
        )
    return api_error(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        exc.code,
        "Provider 凭据不可用，请联系管理员检查连接配置。",
    )


# Provider failures the answer path already survives (it records a
# generation_failed turn); here they become a readable 503 instead of a 500.
_PROVIDER_FAILURES = (
    httpx.HTTPError,
    TimeoutError,
    ProviderCircuitOpenError,
    ProviderUnavailableError,
    ProviderInvalidResponseError,
    ProviderRequestNotSentError,
)


def _provider_unavailable_error() -> HTTPException:
    return api_error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "retrieval_provider_unavailable",
        "检索所需的模型服务暂时不可用，请稍后重试；本次没有检索结果。",
    )


def provider_failure_error(exc: BaseException, *, action: str) -> HTTPException | None:
    """The readable error for a provider failure during a retrieval run, or
    ``None`` when ``exc`` is not a provider failure (it then propagates)."""

    if isinstance(exc, ModelBudgetExceededError):
        return api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            exc.code,
            f"模型预算已用尽或暂时不可用，暂不能运行{action}。",
        )
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {401, 403}:
        # A rejected key is a configuration problem, not an outage: retrying
        # later will not help, so it must not read as "temporarily unavailable".
        return api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "retrieval_provider_credentials_rejected",
            "模型服务拒绝了当前连接凭据，请联系管理员检查 Provider 连接配置。",
        )
    if isinstance(exc, _PROVIDER_FAILURES):
        return _provider_unavailable_error()
    return None


PROVIDER_RUN_FAILURES = (ModelBudgetExceededError, *_PROVIDER_FAILURES)


async def _rollback_active_transaction(db: AsyncSession) -> None:
    """Release settings/retrieval read state before returning a configuration 422."""

    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.rollback()


@router.post(
    "/knowledge-bases/{kb_id}/retrieval/debug",
    response_model=list[CandidateOut],
)
async def retrieval_debug(
    kb_id: uuid.UUID,
    payload: RetrievalDebugRequest,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> list[CandidateOut]:
    ensure_demo_capability(context, "retrieval_debug")
    user = context.user
    await require_kb_ai_consume(kb_id, user, db)
    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.commit()
    try:
        await preflight_user_budget(db, user.id)
    except UserBudgetExceededError as exc:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            exc.code,
            "今日个人模型额度已用尽，暂不能运行检索调试。",
        ) from exc
    runtime_settings = None
    workspace_id = None
    if isinstance(db, AsyncSession):
        kb = await db.get(KnowledgeBase, kb_id)
        if kb is None or kb.workspace_id is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge base not found")
        workspace_id = kb.workspace_id
        try:
            runtime_settings, budget_state = await resolve_workspace_runtime_settings(
                db, kb.workspace_id, await get_effective_settings(db)
            )
        except ProviderConnectionConfigurationError as exc:
            await _rollback_active_transaction(db)
            raise _provider_configuration_error(exc) from exc
        except ProviderCredentialError as exc:
            await _rollback_active_transaction(db)
            raise _provider_credential_error(exc) from exc
        except ModelPricingConfigurationError as exc:
            await _rollback_active_transaction(db)
            raise _pricing_configuration_error(exc) from exc
        if budget_state["state"] in {"circuit_open", "fallback_unavailable"}:
            raise api_error(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "workspace_budget_circuit_open",
                "工作区模型预算当前不可用于检索调试。",
            )
    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.commit()
    attribution_token = None
    if workspace_id is not None:
        debug_key = f"retrieval-debug:{kb_id}:{user.id}:{uuid.uuid4()}"
        attribution_token = set_cost_attribution(
            CostAttribution(
                workspace_id=workspace_id,
                user_id=user.id,
                request_id=debug_key,
                logical_request_key=debug_key,
            )
        )
    try:
        try:
            candidates = await retrieve(
                db,
                payload.query,
                [kb_id],
                top_k=payload.top_k,
                runtime_settings=runtime_settings,
            )
        except ProviderConnectionConfigurationError as exc:
            await _rollback_active_transaction(db)
            raise _provider_configuration_error(exc) from exc
        except ProviderCredentialError as exc:
            await _rollback_active_transaction(db)
            raise _provider_credential_error(exc) from exc
        except ModelPricingConfigurationError as exc:
            await _rollback_active_transaction(db)
            raise _pricing_configuration_error(exc) from exc
        except PROVIDER_RUN_FAILURES as exc:
            await _rollback_active_transaction(db)
            raise provider_failure_error(exc, action="检索调试") from exc
    finally:
        if attribution_token is not None:
            reset_cost_attribution(attribution_token)
    return [
        CandidateOut(
            chunk_id=candidate.chunk_id,
            document_id=candidate.document_id,
            document_version_id=candidate.document_version_id,
            knowledge_base_id=candidate.knowledge_base_id,
            seq=candidate.seq,
            score=candidate.score,
            rerank_score=candidate.rerank_score,
            vector_score=candidate.vector_score,
            keyword_score=candidate.keyword_score,
            fusion_score=candidate.fusion_score,
            heading_path=candidate.heading_path,
            page_from=candidate.page_from,
            page_to=candidate.page_to,
            snippet=candidate.content[:500],
            block_type=candidate.block_type,
            asset_id=candidate.asset_id,
            source_ref=candidate.source_ref,
            parser_name=candidate.parser_name,
            parse_confidence=candidate.parse_confidence,
            bbox=candidate.bbox,
            neighbor_of=getattr(candidate, "neighbor_of", None),
        )
        for candidate in candidates
    ]
