"""Single-entry assistant endpoint with deterministic, auditable routing."""
import contextlib
import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.agent.tools import sanitize_prompt_input
from app.assistant.intent_router import (
    AssistantIntentRouter,
    ConversationState,
    RouteDecision,
    conversation_state_from,
    task_ticket_keys,
)
from app.db import detached_session, get_db
from app.deps import (
    AuthContext,
    get_auth_context,
    require_kb_ai_consume,
    require_kb_permission,
)
from app.ingestion.tokenizer import estimate_tokens
from app.models.agent import AgentRun, AgentStep
from app.models.conversation import Conversation, Message
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.observability.budget import (
    ModelBudgetExceededError,
    UserBudgetExceededError,
    UserBudgetOverdraftExceededError,
    preflight_user_budget,
)
from app.observability.cost_context import CostAttribution, reset_cost_attribution, set_cost_attribution
from app.schemas.assistant import AssistantConfigOut, AssistantTurnRequest
from app.schemas.chat import ChatRequest
from app.services.agent_run_service import (
    AgentRunPlanningCancelled,
    AgentRunPreparationError,
    AgentRunWritePermissionRequired,
    attach_task_messages,
    default_agent_run_coordinator,
)
from app.services import chat_service
from app.services.chat_turn_coordinator import ChatTurnRequest
from app.services.demo_service import demo_runtime_settings
from app.services.provider_connection_service import (
    ProviderConnectionConfigurationError,
    ProviderCredentialError,
    provider_runtime_error_detail,
)
from app.services.settings_service import get_assistant_entry_mode, get_effective_settings
from app.services.workspace_ai_policy import resolve_workspace_runtime_settings
from app.api.v1.chat import (
    _require_workspace_access,
    _resume_buffered_stream,
    _scope_for_turn,
    _streaming_response,
    chat_turn_coordinator,
)
from app.services.chat_event_buffer import chat_event_buffer


router = APIRouter()
intent_router = AssistantIntentRouter()


def _provider_error_event(
    exc: ProviderConnectionConfigurationError | ProviderCredentialError,
) -> dict:
    return {"type": "error", **provider_runtime_error_detail(exc)}


@router.get("/assistant/config", response_model=AssistantConfigOut)
async def assistant_config(
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> AssistantConfigOut:
    return AssistantConfigOut(assistant_entry_mode=await get_assistant_entry_mode(db))


async def _recent_untrusted_context(
    db: AsyncSession, conversation_id: uuid.UUID | None
) -> list[dict[str, str]]:
    if conversation_id is None:
        return []
    rows = list(
        await db.scalars(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.message_kind == "chat",
            )
            .order_by(Message.created_at.desc())
            .limit(6)
        )
    )
    kept: list[dict[str, str]] = []
    used = 0
    for message in reversed(rows):
        content = sanitize_prompt_input(message.content)
        tokens = estimate_tokens(content)
        remaining = 1200 - used
        if remaining <= 0:
            break
        if tokens > remaining:
            content = content[: max(0, remaining * 4)]
            tokens = estimate_tokens(content)
        if content:
            kept.append({"role": message.role, "content": content})
            used += tokens
    return kept


_STATE_MESSAGES = 8


async def _conversation_state(
    db: AsyncSession,
    payload: AssistantTurnRequest,
    context: AuthContext,
) -> ConversationState:
    """Bounded follow-up state for routing (U-01): validated ticket keys only.

    Nothing is read unless the caller may read the conversation; a denied or
    missing conversation simply yields no state and the turn fails later with
    the usual scope error.
    """

    keys: list[str] = []
    if payload.resolved_ticket_key:
        keys.append(payload.resolved_ticket_key)
    if payload.conversation_id is not None:
        conversation = await db.get(Conversation, payload.conversation_id)
        if conversation is not None:
            try:
                await chat_service.require_conversation_access(
                    db, conversation, context.user, demo_session_id=context.demo_session_id
                )
            except HTTPException:
                conversation = None
        if conversation is not None:
            rows = (
                await db.execute(
                    select(Message.role, Message.message_kind, Message.content, AgentRun)
                    .outerjoin(AgentRun, (AgentRun.id == Message.agent_run_id)
                               & (AgentRun.source_conversation_id == Message.conversation_id)
                               & (AgentRun.user_id == conversation.user_id))
                    .options(selectinload(AgentRun.steps).defer(AgentStep.execution_payload))
                    .where(Message.conversation_id == conversation.id)
                    .order_by(Message.created_at.desc())
                    .limit(_STATE_MESSAGES)
                )
            ).all()
            derived = conversation_state_from(
                [(role, kind or "chat", (content or "") if role == "user" else " ".join(task_ticket_keys(run)))
                 for role, kind, content, run in reversed(rows)]
            )
            keys.extend(key for key in derived.ticket_keys if key not in keys)
    return ConversationState(tuple(keys[:3]))


def _task_question(payload: AssistantTurnRequest, decision: RouteDecision) -> str:
    """The planner sees which ticket a follow-up means, in words the user can
    read back on the task; the note names the object and adds no action."""

    if decision.resolved_ticket_key is None:
        return payload.input
    return f"{payload.input}（所指工单：{decision.resolved_ticket_key}）"


def _clarification_event(decision: RouteDecision) -> dict:
    key = decision.resolved_ticket_key
    if decision.ambiguity == "missing_target":
        return {
            "type": "clarification_required",
            "kind": "missing_target",
            "message": "要处理哪一张工单？请提供工单号（例如 IT-101）。",
            "needs": "ticket_key",
            "options": [{"handling": "answer", "label": "只查资料"}],
        }
    if decision.ambiguity == "missing_action" and key:
        return {
            "type": "clarification_required",
            "kind": "missing_action",
            "message": (
                f"你想对工单 {key} 做什么？可以先查看进度；如需更新，请直接说明要怎么改，"
                f"例如“把 {key} 标记为已解决”。"
            ),
            "ticket_key": key,
            "options": [
                {
                    "handling": "task",
                    "label": f"查看 {key} 进度",
                    "input": f"查看工单 {key} 的进度",
                },
                {"handling": "answer", "label": "只查资料"},
            ],
        }
    if decision.ambiguity == "unsupported":
        return {
            "type": "clarification_required",
            "kind": "unsupported",
            "message": "助手目前只能回答资料问题，或查询、创建、更新 IT 工单。",
            "options": [{"handling": "answer", "label": "改为查资料"}],
        }
    return {
        "type": "clarification_required",
        "kind": "action_or_advice",
        "message": "你希望只查找处理方法，还是要创建或更新工单？",
        "options": [
            {"handling": "answer", "label": "只查资料"},
            {"handling": "task", "label": "执行任务"},
        ],
    }


async def _task_scope(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    user: User,
    payload: AssistantTurnRequest,
    *,
    demo_session_id: str | None = None,
) -> tuple[list[uuid.UUID], list[dict[str, str]]]:
    chat_payload = ChatRequest(
        conversation_id=payload.conversation_id,
        question=payload.input,
        knowledge_base_ids=(
            None if payload.conversation_id is not None else payload.knowledge_base_ids
        ),
    )
    scope = await _scope_for_turn(
        workspace_id,
        chat_payload,
        user,
        db,
        demo_session_id=demo_session_id,
    )
    rows = (
        await db.execute(
            select(KnowledgeBase.id, KnowledgeBase.name).where(KnowledgeBase.id.in_(scope))
        )
    ).all()
    labels = [{"id": str(kb_id), "name": name} for kb_id, name in rows]
    return scope, labels


async def _answer_events(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    user: User,
    payload: AssistantTurnRequest,
    *,
    turn_id: uuid.UUID | None = None,
    logical_request_key: str | None = None,
    demo_session_id: str | None = None,
    demo_expires_at=None,
) -> AsyncIterator[dict]:
    chat_payload = ChatRequest(
        conversation_id=payload.conversation_id,
        question=payload.input,
        knowledge_base_ids=(
            None if payload.conversation_id is not None else payload.knowledge_base_ids
        ),
    )
    scope = await _scope_for_turn(
        workspace_id,
        chat_payload,
        user,
        db,
        demo_session_id=demo_session_id,
    )
    turn_stream = chat_turn_coordinator.stream_turn(
        ChatTurnRequest(
            db=db,
            kb_ids=scope,
            workspace_id=workspace_id,
            user=user,
            payload=chat_payload,
            turn_id=turn_id,
            logical_request_key=logical_request_key,
            demo_session_id=demo_session_id,
            demo_expires_at=demo_expires_at,
        )
    )
    async with contextlib.aclosing(turn_stream):
        async for event in turn_stream:
            yield event


async def _task_events(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    user: User,
    payload: AssistantTurnRequest,
    decision: RouteDecision,
    *,
    demo_session_id: str | None = None,
    demo_expires_at=None,
) -> AsyncIterator[dict]:
    try:
        scope, labels = await _task_scope(
            db,
            workspace_id,
            user,
            payload,
            demo_session_id=demo_session_id,
        )
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        yield {
            "type": "permission_denied" if exc.status_code == 403 else "scope_required",
            "code": detail.get("code", "assistant_scope_unavailable"),
            "message": detail.get("message", "当前资料范围不可用于任务处理。"),
        }
        return

    selected_id = payload.task_knowledge_base_id
    if selected_id is not None and selected_id not in scope:
        yield {
            "type": "permission_denied",
            "code": "task_knowledge_base_access_denied",
            "message": "所选任务知识库不在当前资料范围或已无权访问。",
            "fallback_handling": "answer",
        }
        return
    if selected_id is None and len(scope) != 1:
        yield {
            "type": "scope_required",
            "message": "请选择本次任务使用的知识库。",
            "knowledge_bases": labels,
        }
        return
    selected_id = selected_id or scope[0]
    if not getattr(user, "is_demo", False):
        try:
            await require_kb_ai_consume(selected_id, user, db)
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            yield {
                "type": "permission_denied",
                "code": detail.get("code", "ai_consume_permission_required"),
                "message": detail.get(
                    "message", "需要单独的 AI 消费权限才能发起此任务。"
                ),
            }
            return

    async def ensure_write_access() -> None:
        try:
            await require_kb_permission(selected_id, user, db, levels=("write", "owner"))
        except HTTPException as exc:
            raise AgentRunWritePermissionRequired(exc.detail) from exc

    source_conversation_id = payload.conversation_id
    task_question = _task_question(payload, decision)

    async def create_source_conversation() -> uuid.UUID:
        # The coordinator invokes this only after budget preflight succeeds,
        # so the Conversation and AgentRun can be committed together.
        conversation = await chat_service.get_or_create_conversation(
            db,
            workspace_id=workspace_id,
            kb_ids=[selected_id],
            user=user,
            conversation_id=None,
            question=task_question,
            demo_session_id=demo_session_id,
            expires_at=demo_expires_at,
        )
        return conversation.id

    context = await _recent_untrusted_context(db, source_conversation_id)
    coordinator = default_agent_run_coordinator()
    try:
        handle = await coordinator.prepare_start(
            db,
            knowledge_base_id=selected_id,
            workspace_id=workspace_id,
            actor_id=user.id,
            question=task_question,
            ensure_write_access=ensure_write_access,
            conversation_context=context,
            source_conversation_id=source_conversation_id,
            create_source_conversation=(
                create_source_conversation if source_conversation_id is None else None
            ),
            routing_mode=payload.handling,
            routing_reason=decision.reason,
            allow_write=decision.requires_write,
            defer_write_permission_until_approval=True,
            demo_session_id=demo_session_id,
            expires_at=demo_expires_at,
            execution_mode="simulated" if getattr(user, "is_demo", False) else "normal",
        )
    except AgentRunPlanningCancelled:
        raise
    except AgentRunWritePermissionRequired:
        yield {
            "type": "permission_denied",
            "code": "agent_write_permission_required",
            "message": "任务包含写入步骤，但你当前没有写权限。",
            "fallback_handling": "answer",
        }
        return
    except (AgentRunPreparationError, ModelBudgetExceededError) as exc:
        yield {
            "type": "error",
            "code": getattr(exc, "code", "model_budget_exhausted"),
            "message": "工作区模型预算暂时无法启动任务。",
        }
        return
    if handle.run is not None and handle.run.source_conversation_id is not None:
        await attach_task_messages(
            db,
            run=handle.run,
            conversation_id=handle.run.source_conversation_id,
        )

    async with contextlib.aclosing(coordinator.stream(handle)) as events:
        async for event in events:
            yield event


async def _assistant_events(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    payload: AssistantTurnRequest,
    context: AuthContext,
    *,
    turn_id: uuid.UUID,
    logical_request_key: str | None = None,
) -> AsyncIterator[dict]:
    user = context.user
    request_key = (logical_request_key or "").strip() or str(turn_id)
    try:
        # Routing is billable and must fail before it creates a Conversation or
        # AgentRun. The provider wrapper receives the same user attribution as
        # the answer or task that follows.
        await preflight_user_budget(db, user.id)
        base_settings = await get_effective_settings(db)
        runtime_settings, _ = await resolve_workspace_runtime_settings(
            db,
            workspace_id,
            base_settings,
        )
        if context.is_demo:
            runtime_settings = demo_runtime_settings(runtime_settings)
        state = await _conversation_state(db, payload, context)
        # Provider wrappers reserve and settle costs in their own sessions;
        # do not keep the request's read transaction open during model I/O.
        if isinstance(db, AsyncSession) and db.in_transaction():
            await db.commit()
        attribution_token = set_cost_attribution(
            CostAttribution(
                workspace_id=workspace_id,
                user_id=user.id,
                request_id=str(turn_id),
                logical_request_key=request_key,
            )
        )
        try:
            decision = await intent_router.decide_with_model(
                payload.input,
                payload.handling,
                runtime_settings=runtime_settings,
                state=state,
            )
        finally:
            reset_cost_attribution(attribution_token)
    except (ProviderConnectionConfigurationError, ProviderCredentialError) as exc:
        yield _provider_error_event(exc)
        return
    except (UserBudgetExceededError, UserBudgetOverdraftExceededError) as exc:
        yield {
            "type": exc.code,
            "code": exc.code,
            "message": "今日个人模型额度已用尽，历史和草稿会保留到明日重置。",
        }
        return
    except ModelBudgetExceededError as exc:
        yield {
            "type": "error",
            "code": getattr(exc, "code", "model_budget_exhausted"),
            "message": "工作区模型预算暂时无法启动助手。",
        }
        return

    yield {
        "type": "route_decided",
        "route": decision.route,
        "reason": decision.reason,
        "handling": payload.handling,
        "task_kind": decision.task_kind,
        "confidence": decision.confidence,
        "fallback": decision.fallback,
        "resolved_ticket_key": decision.resolved_ticket_key,
    }
    if decision.route == "cancelled":
        # Nothing was created for this turn; the client drops any pending
        # clarification it was holding.
        yield {
            "type": "clarification_cancelled",
            "message": "好的，已取消，这条请求不会被处理。",
        }
        return
    if decision.route == "clarify":
        yield _clarification_event(decision)
        return
    source = (
        _answer_events(
            db,
            workspace_id,
            user,
            payload,
            turn_id=turn_id,
            logical_request_key=request_key,
            demo_session_id=context.demo_session_id,
            demo_expires_at=context.expires_at if context.is_demo else None,
        )
        if decision.route == "answer"
        else _task_events(
            db,
            workspace_id,
            user,
            payload,
            decision,
            demo_session_id=context.demo_session_id,
            demo_expires_at=context.expires_at if context.is_demo else None,
        )
    )
    try:
        async with contextlib.aclosing(source):
            async for event in source:
                yield event
    except (ProviderConnectionConfigurationError, ProviderCredentialError) as exc:
        yield _provider_error_event(exc)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        yield {
            "type": (
                "permission_denied"
                if exc.status_code == status.HTTP_403_FORBIDDEN
                else "error"
            ),
            "code": detail.get("code", "assistant_turn_failed"),
            "message": detail.get("message", "助手处理失败。"),
        }


@router.post("/workspaces/{workspace_id}/assistant/turns")
async def assistant_turn(
    workspace_id: uuid.UUID,
    payload: AssistantTurnRequest,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", max_length=200)
    ] = None,
) -> StreamingResponse:
    user = context.user
    await _require_workspace_access(workspace_id, user, db)
    # Release the request's read transaction before routing or resuming the
    # independent producer. Detached ORM values remain available to the turn.
    if isinstance(db, AsyncSession):
        await db.close()
    if last_event_id:
        return await _resume_buffered_stream(
            last_event_id=last_event_id,
            workspace_id=workspace_id,
            context=context,
        )

    logical_request_key = (idempotency_key or "").strip() or None

    def source_factory(turn_id: uuid.UUID) -> AsyncIterator[dict]:
        async def source() -> AsyncIterator[dict]:
            async with detached_session(db) as producer_db:
                assistant_stream = _assistant_events(
                    producer_db,
                    workspace_id,
                    payload,
                    context,
                    turn_id=turn_id,
                    logical_request_key=logical_request_key or str(turn_id),
                )
                async with contextlib.aclosing(assistant_stream):
                    async for event in assistant_stream:
                        yield event

        return source()

    _, events = await chat_event_buffer.start(
        user_id=user.id,
        workspace_id=workspace_id,
        demo_session_id=context.demo_session_id,
        source_factory=source_factory,
        idempotency_key=idempotency_key,
    )
    return await _streaming_response(
        events,
        include_admin_metrics=(context.user.role == "admin" and not context.is_demo),
    )
