"""Chat turn workflow with explicit durable checkpoints.

The HTTP route owns authentication and response conversion. This module owns
the conversation workflow, streaming error semantics, and database commits.
"""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Required, TypedDict

from anyio import CancelScope
from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import api_error
from app.config import settings
from app.models.conversation import Message
from app.models.user import User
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
from app.rag.execution import (
    RagCompleted,
    RagCorrectionStart,
    RagDelta,
    RagExecutionEngine,
    RagExecutionRequest,
    RagProgress,
    RagVerification,
)
from app.schemas.chat import ChatRequest
from app.services import chat_service
from app.services.audit_service import record_audit_log
from app.services.chat_turn_lease import (
    ChatTurnLeaseConflict,
    ChatTurnLeaseHandle,
    ChatTurnLeaseLost,
    acquire_chat_turn_lease,
    renew_chat_turn_lease,
    require_chat_turn_lease,
    release_chat_turn_lease,
)
from app.services.demo_service import demo_runtime_settings
from app.services.provider_connection_service import (
    ProviderConnectionConfigurationError,
    ProviderCredentialError,
    provider_runtime_error_detail,
)
from app.services.memory_service import (
    active_memory_context,
    extract_memories,
    format_personal_history_answer,
    is_personal_history_query,
    lookup_personal_history_utterances,
)
from app.services.settings_service import get_effective_settings
from app.services.workspace_ai_policy import (
    public_budget_state,
    resolve_workspace_runtime_settings,
)

logger = logging.getLogger(__name__)


class ChatEvent(TypedDict, total=False):
    type: Required[
        Literal[
            "started",
            "phase",
            "delta",
            "verification",
            "correction_start",
            "error",
            "done",
            "clarification_required",
        ]
    ]
    event_id: str
    turn_id: str
    sequence: int
    stage: str
    phase: str
    context: Any
    details: Any
    budget: dict[str, str]
    delta: str
    provisional: bool
    supported: bool
    coverage: str | None
    code: str
    message: str
    capability: str | None
    kind: str
    needs: str
    options: list[dict[str, Any]]
    message_id: str
    user_message_id: str
    conversation_id: str
    citations: list[dict[str, Any]]
    confidence: float
    verification_status: str
    verification_reason: str
    trace_id: str | None
    route: str | None
    tool_calls: list[dict[str, Any]]
    execution: dict[str, Any]


def _failure_usage(exc: Exception) -> tuple[dict | None, int, int, int, float]:
    execution = getattr(exc, "rag_execution", None)
    if not isinstance(execution, dict):
        return None, 0, 0, 0, 0.0
    cost = execution.get("cost")
    return (
        execution,
        max(0, int(getattr(exc, "rag_token_in", 0) or 0)),
        max(0, int(getattr(exc, "rag_token_out", 0) or 0)),
        max(0, int(execution.get("latency_ms") or 0)),
        max(0.0, float(cost)) if cost is not None else 0.0,
    )


async def load_history(db: AsyncSession, conversation_id: uuid.UUID) -> list[dict]:
    """Load complete prior user/assistant turns for planning and context."""
    rows = list(
        await db.scalars(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.role.in_(["user", "assistant"]),
                Message.message_kind == "chat",
            )
            .order_by(Message.created_at.asc())
        )
    )
    history: list[dict] = []
    index = 0
    while index < len(rows):
        message = rows[index]
        next_message = rows[index + 1] if index + 1 < len(rows) else None
        if message.role != "user" or next_message is None or next_message.role != "assistant":
            index += 1
            continue
        if next_message.content not in chat_service.NON_ANSWER_ASSISTANT_MESSAGES:
            history.extend(
                [
                    {"role": "user", "content": message.content},
                    {"role": "assistant", "content": next_message.content},
                ]
            )
        index += 2
    return history


@dataclass(frozen=True)
class ChatTurnRequest:
    db: AsyncSession
    kb_ids: list[uuid.UUID]
    workspace_id: uuid.UUID
    user: User
    payload: ChatRequest
    turn_id: uuid.UUID | None = None
    logical_request_key: str | None = None
    demo_session_id: str | None = None
    demo_expires_at: datetime | None = None


@dataclass(frozen=True)
class ChatTurnDependencies:
    rag_engine: RagExecutionEngine
    get_or_create_conversation: Callable[..., Awaitable[Any]]
    load_history: Callable[[AsyncSession, uuid.UUID], Awaitable[list[dict]]]
    get_settings: Callable[[AsyncSession], Awaitable[dict[str, Any]]]
    resolve_workspace_settings: Callable[
        [AsyncSession, uuid.UUID, dict[str, Any]], Awaitable[tuple[dict[str, Any], dict[str, Any]]]
    ]
    load_memories: Callable[..., Awaitable[list[dict]]]
    extract_memories: Callable[..., Awaitable[Any]]
    record_audit: Callable[..., Awaitable[Any]]
    save_assistant_message: Callable[..., Awaitable[tuple[uuid.UUID, list[dict[str, Any]]]]]
    save_budget_exhausted_message: Callable[..., Awaitable[tuple[uuid.UUID, list[dict[str, Any]]]]]
    save_failed_message: Callable[..., Awaitable[tuple[uuid.UUID, list[dict[str, Any]]]]]
    save_cancelled_message: Callable[..., Awaitable[uuid.UUID | None]]
    preflight_user_budget: Callable[..., Awaitable[None]]
    acquire_turn_lease: Callable[..., Awaitable[ChatTurnLeaseHandle]] | None = None
    renew_turn_lease: Callable[..., Awaitable[ChatTurnLeaseHandle | None]] | None = None
    require_turn_lease: Callable[..., Awaitable[None]] | None = None
    release_turn_lease: Callable[..., Awaitable[None]] | None = None


def default_chat_turn_dependencies(rag_engine: RagExecutionEngine) -> ChatTurnDependencies:
    return ChatTurnDependencies(
        rag_engine=rag_engine,
        get_or_create_conversation=chat_service.get_or_create_conversation,
        load_history=load_history,
        get_settings=get_effective_settings,
        resolve_workspace_settings=resolve_workspace_runtime_settings,
        load_memories=active_memory_context,
        extract_memories=extract_memories,
        record_audit=record_audit_log,
        save_assistant_message=chat_service.save_assistant_message,
        save_budget_exhausted_message=(chat_service.save_budget_exhausted_assistant_message),
        save_failed_message=chat_service.save_failed_assistant_message,
        save_cancelled_message=chat_service.save_cancelled_assistant_message,
        preflight_user_budget=preflight_user_budget,
        acquire_turn_lease=acquire_chat_turn_lease,
        renew_turn_lease=renew_chat_turn_lease,
        require_turn_lease=require_chat_turn_lease,
        release_turn_lease=release_chat_turn_lease,
    )


class ChatTurnCoordinator:
    def __init__(self, dependencies: ChatTurnDependencies) -> None:
        self.dependencies = dependencies
        # This process-local lock avoids needless database contention. The
        # durable lease remains authoritative across workers and replicas.
        self._turn_locks: dict[uuid.UUID, asyncio.Lock] = {}

    async def _acquire_turn_lock(self, conversation_id: uuid.UUID) -> asyncio.Lock:
        lock = self._turn_locks.setdefault(conversation_id, asyncio.Lock())
        if lock.locked():
            raise api_error(
                status.HTTP_409_CONFLICT,
                "conversation_turn_in_progress",
                "该会话已有一轮回答正在生成。",
            )
        await lock.acquire()
        return lock

    def _release_turn_lock(self, conversation_id: uuid.UUID, lock: asyncio.Lock) -> None:
        lock.release()
        if self._turn_locks.get(conversation_id) is lock:
            self._turn_locks.pop(conversation_id, None)

    async def _handle_budget_exceeded(
        self,
        *,
        exc: ModelBudgetExceededError,
        db: AsyncSession,
        user: User,
        workspace_id: uuid.UUID,
        conversation_id: uuid.UUID,
        question: str,
        runtime_settings: dict[str, Any] | None,
        fence_terminal_write: Callable[[], Awaitable[None]],
    ) -> AsyncGenerator[ChatEvent, None]:
        """Yield events for a ModelBudgetExceededError. finding-04 extraction."""
        execution, token_in, token_out, latency_ms, execution_cost = _failure_usage(exc)
        is_workspace_circuit = getattr(exc, "code", "") == "workspace_budget_circuit_open"
        if is_workspace_circuit:
            await self.dependencies.record_audit(
                db,
                actor_id=user.id,
                action="workspace.budget_circuit_open",
                resource_type="workspace",
                resource_id=workspace_id,
                metadata={"reason": "reservation_threshold"},
                commit=False,
            )
            await db.commit()
        try:
            await fence_terminal_write()
        except ChatTurnLeaseLost:
            yield {
                "type": "error",
                "code": ChatTurnLeaseLost.code,
                "message": "会话租约已失效，请查询最终状态后重试。",
            }
            return
        message_id, citations = await self.dependencies.save_budget_exhausted_message(
            conversation_id,
            question,
            runtime_settings=runtime_settings,
            latency_ms=latency_ms,
            token_in=token_in,
            token_out=token_out,
            cost=execution_cost,
            execution=execution,
            verification_reason=(
                "workspace_budget_circuit" if is_workspace_circuit else "budget_exhausted"
            ),
            db=db,
        )
        yield {
            "type": "error",
            "code": (
                "workspace_budget_circuit_open"
                if is_workspace_circuit
                else "model_budget_exhausted"
            ),
            "message": (
                "工作区模型预算已熔断；可继续浏览知识库和历史记录。"
                if is_workspace_circuit
                else chat_service.CHAT_BUDGET_EXHAUSTED_MESSAGE
            ),
        }
        done_event: ChatEvent = {
            "type": "done",
            "message_id": str(message_id),
            "conversation_id": str(conversation_id),
            "citations": citations,
            "confidence": 0.0,
            "verification_status": "unsupported",
            "verification_reason": (
                "workspace_budget_circuit" if is_workspace_circuit else "budget_exhausted"
            ),
            "trace_id": None,
            "route": None,
            "tool_calls": [],
        }
        if execution is not None:
            done_event["execution"] = execution
        yield done_event

    async def _handle_generic_failure(
        self,
        *,
        exc: Exception,
        db: AsyncSession,
        conversation_id: uuid.UUID,
        question: str,
        runtime_settings: dict[str, Any] | None,
        visible_answer: bool,
        fence_terminal_write: Callable[[], Awaitable[None]],
    ) -> AsyncGenerator[ChatEvent, None]:
        """Yield events for an unexpected Exception. finding-04 extraction."""
        if isinstance(exc, ChatTurnLeaseLost):
            yield {
                "type": "error",
                "code": exc.code,
                "message": "会话租约已失效，请查询最终状态后重试。",
            }
            return
        execution, token_in, token_out, latency_ms, execution_cost = _failure_usage(exc)
        failure_reason = "generation_failed"
        failure_message = chat_service.CHAT_FAILURE_MESSAGE
        configuration_failure = False
        configuration_detail: dict = {}
        if isinstance(exc, ModelPricingConfigurationError):
            configuration_failure = True
            failure_reason = exc.code
            failure_message = chat_service.chat_configuration_failure_message(exc.code)
        elif isinstance(exc, (ProviderConnectionConfigurationError, ProviderCredentialError)):
            configuration_failure = True
            configuration_detail = provider_runtime_error_detail(exc)
            failure_reason = exc.code
            failure_message = configuration_detail["message"]
        try:
            await fence_terminal_write()
        except ChatTurnLeaseLost:
            yield {
                "type": "error",
                "code": ChatTurnLeaseLost.code,
                "message": "会话租约已失效，请查询最终状态后重试。",
            }
            return
        message_id, citations = await self.dependencies.save_failed_message(
            conversation_id,
            question,
            runtime_settings=runtime_settings,
            latency_ms=latency_ms,
            token_in=token_in,
            token_out=token_out,
            cost=execution_cost,
            execution=execution,
            content=failure_message,
            verification_reason=failure_reason,
            db=db,
        )
        if visible_answer:
            yield {
                "type": "correction_start",
                "reason": failure_reason,
            }
        yield {
            "type": "delta",
            "delta": failure_message,
            "provisional": False,
        }
        if configuration_failure:
            yield {
                "type": "error",
                **configuration_detail,
                "code": failure_reason,
                "message": failure_message,
            }
        done_event: ChatEvent = {
            "type": "done",
            "message_id": str(message_id),
            "conversation_id": str(conversation_id),
            "citations": citations,
            "confidence": 0.0,
            "verification_status": "unsupported",
            "verification_reason": failure_reason,
            "trace_id": None,
            "route": None,
            "tool_calls": [],
        }
        if execution is not None:
            done_event["execution"] = execution
        yield done_event

    async def _stream_rag_events(
        self,
        *,
        rag_request: RagExecutionRequest,
        db: AsyncSession,
        conversation_id: uuid.UUID,
        runtime_settings: dict[str, Any] | None,
        fence_terminal_write: Callable[[], Awaitable[None]],
        visible_answer: bool,
    ) -> AsyncGenerator[tuple[ChatEvent, bool, bool, bool], None]:
        """Translate RagEvents into ChatEvents.

        finding-04 extraction. Yields ``(event, visible_answer, completed,
        terminal_persisted)`` tuples so the caller can keep its own copy of
        the mutable state without sharing a closure.
        """
        completed = False
        terminal_persisted = False
        async with contextlib.aclosing(
            self.dependencies.rag_engine.stream(rag_request)
        ) as rag_events:
            async for event in rag_events:
                if isinstance(event, RagProgress):
                    if event.stage == "clarification_required":
                        yield {
                            "type": "clarification_required", "kind": "missing_entity",
                            "message": (event.details or {}).get("message", "请提供所指对象的名称。"),
                            "needs": "entity_name", "options": [],
                        }, visible_answer, completed, terminal_persisted
                        continue
                    body: dict[str, Any] = {
                        "type": "phase",
                        "stage": event.stage,
                        "phase": event.stage,
                    }
                    if event.details is not None:
                        key = (
                            "context"
                            if event.stage == "context_packed"
                            else "details"
                        )
                        body[key] = event.details
                    yield body, visible_answer, completed, terminal_persisted
                    continue
                if isinstance(event, RagDelta):
                    visible_answer = visible_answer or bool(event.delta)
                    yield {
                        "type": "delta",
                        "delta": event.delta,
                        "provisional": event.provisional,
                    }, visible_answer, completed, terminal_persisted
                    continue
                if isinstance(event, RagVerification):
                    yield {
                        "type": "verification",
                        "supported": event.supported,
                        "status": event.status,
                        "reason": event.reason,
                        "coverage": event.coverage,
                        "confidence": event.confidence,
                    }, visible_answer, completed, terminal_persisted
                    continue
                if isinstance(event, RagCorrectionStart):
                    visible_answer = False
                    yield {
                        "type": "correction_start",
                        "reason": event.reason,
                    }, visible_answer, completed, terminal_persisted
                    continue
                if not isinstance(event, RagCompleted):
                    continue

                execution_cost = event.execution.get("cost")
                try:
                    await fence_terminal_write()
                    message_id, citations = (
                        await self.dependencies.save_assistant_message(
                            conversation_id,
                            event.answer,
                            event.messages,
                            event.candidates,
                            int(event.execution.get("latency_ms") or 0),
                            confidence=event.verification.confidence,
                            aligned_candidates=event.verification.citations,
                            runtime_settings=runtime_settings,
                            token_in=event.token_in,
                            token_out=event.token_out,
                            cost=(
                                float(execution_cost)
                                if execution_cost is not None
                                else None
                            ),
                            trace_id=event.trace_id,
                            verification_status=event.verification.status,
                            verification_reason=event.verification.reason,
                            verification_mode=event.verification.verification_mode,
                            standalone_question=event.execution.get("standalone_question"),
                            question_resolution=event.execution.get("question_resolution"),
                            turn_trace=event.turn_trace,
                            db=db,
                        )
                    )
                except Exception as exc:
                    setattr(exc, "rag_execution", event.execution)
                    setattr(exc, "rag_token_in", event.token_in)
                    setattr(exc, "rag_token_out", event.token_out)
                    raise
                terminal_persisted = True
                completed = True
                changed = any(c.get("source_available") is False for c in citations)
                yield {
                    "type": "done",
                    "message_id": str(message_id),
                    "conversation_id": str(conversation_id),
                    "citations": citations,
                    "confidence": event.verification.confidence,
                    "verification_status": "partial" if changed else event.verification.status,
                    "verification_reason": "citation_source_changed" if changed else event.verification.reason,
                    "verification_mode": event.verification.verification_mode,
                    "trace_id": event.trace_id,
                    "route": event.route,
                    "tool_calls": event.tool_calls,
                    "execution": event.execution,
                }, visible_answer, completed, terminal_persisted
                break

    async def _cleanup_turn_resources(
        self,
        *,
        turn_lock: asyncio.Lock | None,
        locked_conversation_id: uuid.UUID | None,
        distributed_lease: ChatTurnLeaseHandle | None,
        lease_heartbeat: asyncio.Task[None] | None,
        lease_stop: asyncio.Event,
        user_message_id: uuid.UUID | None,
        terminal_persisted: bool,
    ) -> None:
        """Outer-finally resource cleanup. finding-04 extraction."""
        lease_stop.set()
        if lease_heartbeat is not None:
            lease_heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await lease_heartbeat
        try:
            if (
                user_message_id is not None
                and not terminal_persisted
                and locked_conversation_id is not None
                and distributed_lease is not None
            ):
                await self._persist_cancelled_turn(
                    locked_conversation_id,
                    user_message_id,
                    distributed_lease,
                )
        finally:
            if turn_lock is not None and locked_conversation_id is not None:
                self._release_turn_lock(locked_conversation_id, turn_lock)
            if (
                distributed_lease is not None
                and self.dependencies.release_turn_lease is not None
            ):
                try:
                    await self.dependencies.release_turn_lease(distributed_lease)
                except Exception as exc:
                    logger.exception(
                        "Chat turn lease release failed: %s", type(exc).__name__
                    )

    async def _persist_cancelled_turn(
        self,
        conversation_id: uuid.UUID,
        user_message_id: uuid.UUID,
        lease_handle: ChatTurnLeaseHandle,
    ) -> None:
        cleanup = asyncio.create_task(
            self.dependencies.save_cancelled_message(
                conversation_id,
                user_message_id,
                lease_handle=lease_handle,
            )
        )
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            try:
                await cleanup
            except Exception as exc:
                logger.warning("Cancelled chat cleanup failed: %s", type(exc).__name__)
        except Exception as exc:
            logger.warning("Cancelled chat cleanup failed: %s", type(exc).__name__)

    async def stream_turn(self, request: ChatTurnRequest) -> AsyncGenerator[ChatEvent, None]:
        """Yield domain events; ChatEventBuffer owns public event identity."""

        inner = self._stream_turn_raw(request)
        try:
            async for event in inner:
                yield event
        finally:
            await inner.aclose()

    async def _stream_turn_raw(self, request: ChatTurnRequest) -> AsyncGenerator[ChatEvent, None]:
        db = request.db
        payload = request.payload
        user = request.user
        workspace_id = request.workspace_id
        turn_lock: asyncio.Lock | None = None
        distributed_lease: ChatTurnLeaseHandle | None = None
        lease_heartbeat: asyncio.Task[None] | None = None
        lease_stop = asyncio.Event()
        lease_lost = asyncio.Event()
        locked_conversation_id = payload.conversation_id
        user_message_id: uuid.UUID | None = None
        terminal_persisted = False

        # Reserve no durable conversation state until we know the user's daily
        # allowance can begin an interactive model turn.
        # Assistant scope reads may have opened a transaction on this session.
        if isinstance(db, AsyncSession) and db.in_transaction():
            await db.commit()
        try:
            await self.dependencies.preflight_user_budget(db, user.id)
        except UserBudgetExceededError as exc:
            yield {
                "type": "error",
                "code": exc.code,
                "message": "今日个人模型额度已用尽，历史和草稿会保留到明日重置。",
            }
            return

        if locked_conversation_id is not None:
            turn_lock = await self._acquire_turn_lock(locked_conversation_id)
        try:
            conversation = await self.dependencies.get_or_create_conversation(
                db,
                workspace_id=workspace_id,
                kb_ids=request.kb_ids,
                user=user,
                conversation_id=payload.conversation_id,
                question=payload.question,
                demo_session_id=request.demo_session_id,
                expires_at=request.demo_expires_at,
            )
            locked_conversation_id = conversation.id
            if turn_lock is None:
                turn_lock = await self._acquire_turn_lock(conversation.id)

            # New conversations must be durable before the lease references
            # them. Existing conversation reads also release their connection
            # before the lease's independent transaction checks out from the pool.
            if db.in_transaction():
                await db.commit()
            if self.dependencies.acquire_turn_lease is not None:
                try:
                    distributed_lease = await self.dependencies.acquire_turn_lease(
                        conversation.id
                    )
                except ChatTurnLeaseConflict as exc:
                    raise api_error(
                        status.HTTP_409_CONFLICT,
                        exc.code,
                        "该会话已有一轮回答正在生成。",
                    ) from exc

                if self.dependencies.renew_turn_lease is not None:
                    async def maintain_lease() -> None:
                        nonlocal distributed_lease
                        interval = max(10.0, settings.chat_turn_lease_seconds / 3)
                        while not lease_stop.is_set():
                            try:
                                await asyncio.wait_for(lease_stop.wait(), timeout=interval)
                                return
                            except TimeoutError:
                                pass
                            # finding-21: assert is stripped under `python -O`.
                            # Use an explicit guard so the heartbeat task exits
                            # cleanly instead of crashing on AttributeError when
                            # the lease factory returns None.
                            if distributed_lease is None:
                                lease_lost.set()
                                return
                            try:
                                refreshed = await self.dependencies.renew_turn_lease(
                                    distributed_lease
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Chat turn lease renewal failed: %s",
                                    type(exc).__name__,
                                )
                                lease_lost.set()
                                return
                            if refreshed is None:
                                lease_lost.set()
                                return
                            distributed_lease = refreshed

                    lease_heartbeat = asyncio.create_task(maintain_lease())

            async def fence_terminal_write() -> None:
                if lease_lost.is_set():
                    raise ChatTurnLeaseLost("chat turn lease renewal failed")
                if (
                    distributed_lease is not None
                    and self.dependencies.require_turn_lease is not None
                ):
                    await self.dependencies.require_turn_lease(db, distributed_lease)

            history = await self.dependencies.load_history(db, conversation.id)
            user_message = Message(
                conversation_id=conversation.id,
                role="user",
                content=payload.question,
            )
            db.add(user_message)
            conversation.updated_at = datetime.now()
            await db.flush()
            user_message_id = user_message.id
            await db.commit()

            runtime_settings: dict[str, Any] | None = None
            attribution_token = None
            visible_answer = False
            try:
                yield {
                    "type": "started",
                    "conversation_id": str(conversation.id),
                    "user_message_id": str(user_message.id),
                }

                base_settings = await self.dependencies.get_settings(db)
                runtime_settings, budget_state = await self.dependencies.resolve_workspace_settings(
                    db, workspace_id, base_settings
                )
                if request.demo_session_id:
                    runtime_settings = demo_runtime_settings(runtime_settings)

                turn_key = (
                    (request.logical_request_key or "").strip()
                    or (str(request.turn_id) if request.turn_id is not None else "")
                    or str(conversation.id)
                )
                attribution_token = set_cost_attribution(
                    CostAttribution(
                        workspace_id=workspace_id,
                        user_id=user.id,
                        conversation_id=conversation.id,
                        request_id=str(request.turn_id) if request.turn_id else turn_key,
                        logical_request_key=turn_key,
                    )
                )
                if budget_state["state"] in {
                    "circuit_open",
                    "fallback_unavailable",
                }:
                    await self.dependencies.record_audit(
                        db,
                        actor_id=user.id,
                        action="workspace.budget_circuit_open",
                        resource_type="workspace",
                        resource_id=workspace_id,
                        metadata=budget_state,
                        commit=False,
                    )
                    await db.commit()
                    yield {
                        "type": "phase",
                        "stage": "budget_circuit",
                        "budget": public_budget_state(budget_state),
                    }
                    message_id, citations = await self.dependencies.save_budget_exhausted_message(
                        conversation.id,
                        payload.question,
                        runtime_settings=runtime_settings,
                        verification_reason="workspace_budget_circuit",
                        db=db,
                    )
                    terminal_persisted = True
                    yield {
                        "type": "error",
                        "code": "workspace_budget_circuit_open",
                        "message": ("工作区模型预算已熔断；可继续浏览知识库和历史记录。"),
                    }
                    yield {
                        "type": "done",
                        "message_id": str(message_id),
                        "conversation_id": str(conversation.id),
                        "citations": citations,
                        "confidence": 0.0,
                        "verification_status": "unsupported",
                        "verification_reason": "workspace_budget_circuit",
                        "trace_id": None,
                        "route": None,
                        "tool_calls": [],
                    }
                    return
                if budget_state["state"] == "fallback":
                    await self.dependencies.record_audit(
                        db,
                        actor_id=user.id,
                        action="workspace.budget_degraded",
                        resource_type="workspace",
                        resource_id=workspace_id,
                        metadata=budget_state,
                        commit=False,
                    )
                    await db.commit()
                    yield {
                        "type": "phase",
                        "stage": "budget_degraded",
                        "budget": public_budget_state(budget_state),
                    }

                # Settings, budget and memory reads use autobegin. End that read
                # transaction before retrieval/provider I/O.
                if db.in_transaction():
                    await db.commit()

                if not request.demo_session_id and is_personal_history_query(payload.question):
                    try:
                        quotes = await lookup_personal_history_utterances(
                            db,
                            user_id=user.id,
                            workspace_id=workspace_id,
                            question=payload.question,
                        )
                    except Exception as exc:
                        await db.rollback()
                        logger.warning("Personal history lookup failed: %s", type(exc).__name__)
                        quotes = []
                    answer = format_personal_history_answer(quotes)
                    await fence_terminal_write()
                    message_id, citations = await self.dependencies.save_assistant_message(
                        conversation.id,
                        answer,
                        [],
                        [],
                        0,
                        confidence=0.0,
                        aligned_candidates=[],
                        runtime_settings=runtime_settings,
                        token_in=0,
                        token_out=0,
                        cost=0.0,
                        trace_id=None,
                        verification_status="unsupported",
                        verification_reason="personal_history_lookup",
                        verification_mode="not_run",
                        standalone_question=payload.question.strip(),
                        question_resolution="original",
                        db=db,
                    )
                    terminal_persisted = True
                    yield {
                        "type": "delta",
                        "delta": answer,
                        "provisional": False,
                    }
                    yield {
                        "type": "done",
                        "message_id": str(message_id),
                        "conversation_id": str(conversation.id),
                        "citations": citations,
                        "confidence": 0.0,
                        "verification_status": "unsupported",
                        "verification_reason": "personal_history_lookup",
                        "verification_mode": "not_run",
                        "trace_id": None,
                        "route": "personal_history",
                        "tool_calls": [],
                        "execution": {
                            "answer_origin": "deterministic",
                            "path": "personal_history_lookup",
                            "model_calls": 0,
                        },
                    }
                    return

                memories = []
                if not request.demo_session_id:
                    try:
                        load_kwargs: dict[str, Any] = {
                            "user_id": user.id,
                            "workspace_id": workspace_id,
                            "question": payload.question,
                            "history": history,
                        }
                        if self.dependencies.load_memories is active_memory_context and runtime_settings:
                            load_kwargs["runtime_settings"] = runtime_settings
                            load_kwargs["budget_state"] = budget_state
                        memories = await self.dependencies.load_memories(db, **load_kwargs)
                    except Exception as exc:
                        await db.rollback()
                        logger.warning("Memory context load failed: %s", type(exc).__name__)
                if db.in_transaction():
                    await db.commit()

                completed = False
                rag_request = RagExecutionRequest(
                    db=db,
                    question=payload.question,
                    kb_ids=request.kb_ids,
                    history=history,
                    memories=memories,
                    runtime_settings=runtime_settings,
                )
                # finding-04 extraction: the per-event translate-and-yield loop
                # is its own generator so _stream_turn_raw only sees the
                # high-level contract: a stream of ChatEvents plus a mutable
                # visible_answer/completed/terminal_persisted triple.
                async for (
                    chat_event,
                    new_visible_answer,
                    new_completed,
                    new_terminal_persisted,
                ) in self._stream_rag_events(
                    rag_request=rag_request,
                    db=db,
                    conversation_id=conversation.id,
                    runtime_settings=runtime_settings,
                    fence_terminal_write=fence_terminal_write,
                    visible_answer=visible_answer,
                ):
                    visible_answer = new_visible_answer
                    completed = new_completed
                    terminal_persisted = new_terminal_persisted
                    yield chat_event

                if not completed:
                    raise RuntimeError("RAG stream ended without a completed result")

                if not request.demo_session_id:
                    try:
                        extract_kwargs: dict[str, Any] = {
                            "user_id": user.id,
                            "workspace_id": workspace_id,
                            "source_message_id": user_message.id,
                            "text": payload.question,
                        }
                        if self.dependencies.extract_memories is extract_memories and runtime_settings:
                            extract_kwargs["runtime_settings"] = runtime_settings
                            extract_kwargs["budget_state"] = budget_state
                        await self.dependencies.extract_memories(db, **extract_kwargs)
                        await db.commit()
                    except Exception as exc:
                        await db.rollback()
                        logger.warning(
                            "Automatic memory extraction failed: %s",
                            type(exc).__name__,
                        )
            except asyncio.CancelledError:
                with CancelScope(shield=True):
                    try:
                        await db.rollback()
                    except Exception as exc:
                        logger.warning(
                            "Cancelled chat rollback failed: %s",
                            type(exc).__name__,
                        )
                return
            except ModelBudgetExceededError as exc:
                if db.in_transaction():
                    await db.rollback()
                async for event in self._handle_budget_exceeded(
                    exc=exc,
                    db=db,
                    user=user,
                    workspace_id=workspace_id,
                    conversation_id=conversation.id,
                    question=payload.question,
                    runtime_settings=runtime_settings,
                    fence_terminal_write=fence_terminal_write,
                ):
                    if event.get("type") == "done":
                        terminal_persisted = True
                    yield event
            except Exception as exc:
                # A failed flush/commit leaves AsyncSession unusable until rollback.
                if db.in_transaction():
                    await db.rollback()
                async for event in self._handle_generic_failure(
                    exc=exc,
                    db=db,
                    conversation_id=conversation.id,
                    question=payload.question,
                    runtime_settings=runtime_settings,
                    visible_answer=visible_answer,
                    fence_terminal_write=fence_terminal_write,
                ):
                    if event.get("type") == "done":
                        terminal_persisted = True
                    yield event
            finally:
                if attribution_token is not None:
                    try:
                        reset_cost_attribution(attribution_token)
                    except ValueError:
                        # Async generators may be closed from a different task
                        # context; that task cannot reset the original token.
                        logger.debug("Chat cost attribution token already left its context")
        finally:
            # Cancellation can occur during history loading, before the inner
            # rollback handler exists. Return that connection before cleanup
            # opens its independent terminal-message and lease transactions.
            with CancelScope(shield=True):
                try:
                    if isinstance(db, AsyncSession) and db.in_transaction():
                        await db.rollback()
                finally:
                    # A rollback error must not strand the process lock,
                    # heartbeat or distributed lease for the next turn.
                    await self._cleanup_turn_resources(
                        turn_lock=turn_lock,
                        locked_conversation_id=locked_conversation_id,
                        distributed_lease=distributed_lease,
                        lease_heartbeat=lease_heartbeat,
                        lease_stop=lease_stop,
                        user_message_id=user_message_id,
                        terminal_persisted=terminal_persisted,
                    )
