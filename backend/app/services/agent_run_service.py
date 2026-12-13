"""Agent Run 深模块：在单一 interface 后收敛工具策略、审批、幂等和审计。"""
import asyncio
from contextlib import ExitStack, aclosing, contextmanager
from contextvars import ContextVar
import base64
import hashlib
import json
import logging
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, AsyncContextManager

from anyio import CancelScope
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.agent.tools import (
    AgentPlan,
    AgentPlanStep,
    ToolPolicyError,
    contains_secret_material,
    is_write_tool,
    sanitize_tool_data,
    sanitize_prompt_input,
    validated_arguments,
)
from app.config import settings
from app.db import SessionLocal
from app.models.agent import AgentRun, AgentStep, Approval
from app.models.conversation import Message
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.user import User
from app.observability.budget import ModelBudgetExceededError, preflight_user_budget
from app.observability.cost_context import CostAttribution, reset_cost_attribution, set_cost_attribution
from app.observability.context import bind_context, reset_context
from app.observability.metrics import (
    observe_approval_safety_violation,
    observe_approval_wait,
    observe_tool,
)
from app.retrieval.pipeline import retrieve_many
from app.rag.execution import (
    RagCompleted,
    RagCorrectionStart,
    RagDelta,
    RagExecutionDependencies,
    RagExecutionEngine,
    RagExecutionRequest,
)
from app.services.audit_service import record_audit_log
from app.services.demo_service import demo_runtime_settings
from app.services.ticket_service import TicketAdapter, get_ticket_adapter
from app.services.memory_service import active_memory_context, extract_memories, memory_clarification
from app.services.settings_service import get_effective_settings
from app.services.workspace_ai_policy import (
    public_budget_state,
    resolve_workspace_runtime_settings,
)
from app.agent.planner import plan_agent_task
from app.services.external_write_service import (
    create_external_write_operation,
    mark_indeterminate,
    mark_inflight,
    mark_succeeded,
    operation_for_approval,
)


@dataclass(frozen=True)
class EvaluationKnowledgeScope:
    task_id: uuid.UUID
    fixture_kb_id: uuid.UUID
    source_kb_id: uuid.UUID
    snapshot_id: uuid.UUID
    version_ids: tuple[uuid.UUID, ...]
    business_date: date


_evaluation_knowledge: ContextVar[tuple[EvaluationKnowledgeScope | None, list[dict]] | None] = ContextVar(
    "evaluation_knowledge", default=None,
)


@contextmanager
def use_evaluation_knowledge(scope: EvaluationKnowledgeScope | None):
    invocations: list[dict] = []
    token = _evaluation_knowledge.set((scope, invocations))
    try:
        yield invocations
    finally:
        _evaluation_knowledge.reset(token)


_SKIP_AUTOMATIC_MEMORY: ContextVar[bool] = ContextVar("skip_agent_memory", default=False)


@contextmanager
def suppress_agent_memory():
    """Internal evaluation boundary; never accepted from a public request."""
    token = _SKIP_AUTOMATIC_MEMORY.set(True)
    try:
        yield
    finally:
        _SKIP_AUTOMATIC_MEMORY.reset(token)


logger = logging.getLogger(__name__)
_TOOL_ERROR_MESSAGES = {
    "model_budget_exhausted": "当前模型预算已用尽，请稍后再试或联系管理员。",
    "workspace_budget_circuit_open": "当前工作区已达到预算上限，请稍后再试或联系管理员。",
    "approval_payload_expired": "审批执行载荷已失效，请重新发起任务。",
    "demo_approval_reviewer_unavailable": "当前没有可用的平台管理员处理模拟审批，请稍后重试。",
}


class AgentRunError(RuntimeError):
    pass


class AgentRunPreparationError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AgentRunWritePermissionRequired(RuntimeError):
    def __init__(self, detail: Any) -> None:
        self.detail = detail
        super().__init__("agent_write_permission_required")


class AgentRunPlanningCancelled(asyncio.CancelledError):
    def __init__(self, run: AgentRun | None) -> None:
        super().__init__()
        self.run = run


def _require_approval_actor(
    approval: Approval,
    *,
    actor_id: uuid.UUID,
    actor_is_admin: bool,
) -> None:
    if actor_is_admin and actor_id != approval.requester_id:
        return
    if (
        approval.self_approval
        and approval.approver_id == actor_id
        and actor_id == approval.requester_id
    ):
        return
    if approval.approver_id == actor_id and actor_id != approval.requester_id:
        return
    raise PermissionError("approval_forbidden")


def _payload_cipher() -> Fernet:
    """取环境密钥；开发模式可从 JWT 密钥做域隔离派生，生产必须显式配置。"""

    configured_key = settings.agent_execution_encryption_key.strip()
    if configured_key:
        try:
            return Fernet(configured_key.encode("ascii"))
        except (UnicodeEncodeError, ValueError) as exc:
            raise AgentRunError("execution_payload_unavailable") from exc
    if not settings.debug:
        raise AgentRunError("execution_payload_unavailable")
    derived = hashlib.sha256(
        f"it-service-agent-execution-payload:v1:{settings.jwt_secret}".encode()
    ).digest()
    return Fernet(base64.urlsafe_b64encode(derived))


def _seal_execution_payload(arguments: dict[str, Any]) -> str:
    plaintext = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return _payload_cipher().encrypt(plaintext).decode("ascii")


def _open_execution_payload(payload: str | None) -> dict[str, Any] | None:
    if not payload:
        return None
    try:
        value = json.loads(_payload_cipher().decrypt(payload.encode("ascii")))
    except (
        AgentRunError,
        InvalidToken,
        UnicodeEncodeError,
        UnicodeDecodeError,
        ValueError,
        json.JSONDecodeError,
    ):
        return None
    return value if isinstance(value, dict) else None


def open_execution_payload_for_reconciliation(payload: str | None) -> dict[str, Any] | None:
    """Expose only the decrypt-and-validate boundary to the admin reconcile flow."""
    return _open_execution_payload(payload)


def _clear_execution_payloads(run: AgentRun) -> None:
    for step in run.steps:
        step.execution_payload = None


EventPublisher = Callable[[dict[str, Any]], Awaitable[None]]
AgentRunEvent = dict[str, Any]


@dataclass(frozen=True)
class AgentRunDependencies:
    get_settings: Callable[..., Awaitable[dict[str, Any]]]
    resolve_settings: Callable[..., Awaitable[tuple[dict[str, Any], dict[str, Any]]]]
    load_memories: Callable[..., Awaitable[list[dict[str, Any]]]]
    planner: Callable[..., Awaitable[AgentPlan]]
    create_record: Callable[..., Awaitable[AgentRun]]
    audit: Callable[..., Awaitable[Any]]
    preflight_user_budget: Callable[..., Awaitable[None]]
    ticket_adapter_factory: Callable[[], TicketAdapter]
    session_factory: Callable[[], AsyncContextManager[AsyncSession]]


@dataclass(frozen=True)
class AgentRunStreamHandle:
    db: AsyncSession
    knowledge_base_id: uuid.UUID
    workspace_id: uuid.UUID
    actor_id: uuid.UUID
    question: str
    plan: AgentPlan | None
    runtime_settings: dict[str, Any]
    run: AgentRun | None
    budget_state: dict[str, Any]
    clarification_message: str | None = None
    memories: tuple[dict[str, Any], ...] = ()


def restrict_agent_plan(plan: AgentPlan, *, question: str, allow_write: bool) -> AgentPlan:
    if not allow_write and any(is_write_tool(step.tool) for step in plan.steps):
        return AgentPlan(steps=[AgentPlanStep(
            tool="search_knowledge",
            arguments={"query": sanitize_prompt_input(question)[:500]},
        )])
    return plan


class AgentRunCoordinator:
    """Own the complete Agent Run lifecycle behind one workflow interface."""

    def __init__(self, dependencies: AgentRunDependencies) -> None:
        self.dependencies = dependencies
        self._cleanup_tasks: set[asyncio.Task[None]] = set()

    async def _start(
        self,
        db: AsyncSession,
        *,
        knowledge_base_id: uuid.UUID,
        workspace_id: uuid.UUID,
        actor_id: uuid.UUID,
        question: str,
        plan: AgentPlan,
        runtime_settings: dict[str, Any],
        run: AgentRun | None,
        publish_event: EventPublisher,
        budget_state: dict[str, Any],
        memories: tuple[dict[str, Any], ...] = (),
    ) -> AgentRun:
        run_key = str(run.id) if run is not None else str(uuid.uuid4())
        attribution_token = set_cost_attribution(
            CostAttribution(
                workspace_id=workspace_id,
                user_id=actor_id,
                agent_run_id=run.id if run is not None else None,
                request_id=run_key,
                logical_request_key=run_key,
            )
        )
        try:
            return await start_agent_run(
                db,
                knowledge_base_id=knowledge_base_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                question=question,
                plan=plan,
                runtime_settings=runtime_settings,
                existing_run=run,
                ticket_adapter=self.dependencies.ticket_adapter_factory(),
                publish_event=publish_event,
                budget_state=budget_state,
                memories=list(memories),
            )
        except asyncio.CancelledError:
            raise
        except AgentRunError:
            raise
        except Exception:
            logger.exception("Unexpected agent run execution failure")
            await fail_unexpected_agent_execution(
                db,
                run=run,
                publish_event=publish_event,
            )
            return run
        finally:
            reset_cost_attribution(attribution_token)

    async def approve(
        self,
        db: AsyncSession,
        *,
        run: AgentRun,
        approval_id: uuid.UUID,
        actor_id: uuid.UUID,
        decision: str,
        ensure_write_access: Callable[[], Awaitable[None]],
        actor_is_admin: bool = False,
    ) -> AgentRun:
        """Own approval replay, permission failure, runtime and attribution."""
        target = next(
            (approval for approval in run.approvals if approval.id == approval_id),
            None,
        )
        if target is None:
            raise AgentRunError("approval_not_found")
        if target.status == "pending":
            _require_approval_actor(
                target,
                actor_id=actor_id,
                actor_is_admin=actor_is_admin,
            )

        runtime_settings: dict[str, Any] = {}
        budget_state: dict[str, Any] | None = None
        attribution_token = None
        if (
            decision == "approved"
            and target.status == "pending"
            and run.execution_mode != "simulated"
        ):
            # Budget preflight owns a short transaction. Complete the initial
            # read phase before it, and acquire the authorization lock only
            # afterwards so that lock stays held through the execution lease.
            if isinstance(db, AsyncSession) and db.in_transaction():
                await db.commit()
            try:
                await self.dependencies.preflight_user_budget(db, run.user_id)
            except ModelBudgetExceededError:
                await fail_agent_run_budget_exceeded(
                    db,
                    run=run,
                    actor_id=actor_id,
                    approval_id=target.id,
                )
                raise
            # Permission revocation workflows serialize on the KB row before
            # touching Permission.  Acquire the same lock before the live
            # write gate and keep it until approve_agent_run commits the
            # execution lease; this makes the lease commit the authorization
            # linearization point without holding a database lock over the
            # external adapter call.
            await _lock_approval_permission_scope(db, run.knowledge_base_id)
            try:
                await ensure_write_access()
            except AgentRunWritePermissionRequired:
                await fail_agent_run_write_permission(
                    db,
                    run=run,
                    actor_id=actor_id,
                    approval_id=target.id,
                )
                raise
            dependencies = self.dependencies
            runtime_settings, budget_state = await dependencies.resolve_settings(
                db,
                run.workspace_id,
                await dependencies.get_settings(db),
            )
            run_key = str(run.id)
            attribution_token = set_cost_attribution(
                CostAttribution(
                    workspace_id=run.workspace_id,
                    user_id=run.user_id,
                    agent_run_id=run.id,
                    request_id=run_key,
                    logical_request_key=run_key,
                )
            )
        try:
            return await approve_agent_run(
                db,
                run_id=run.id,
                approval_id=approval_id,
                actor_id=actor_id,
                decision=decision,
                runtime_settings=runtime_settings,
                budget_state=budget_state,
                ticket_adapter=self.dependencies.ticket_adapter_factory(),
                actor_is_admin=actor_is_admin,
            )
        finally:
            if attribution_token is not None:
                reset_cost_attribution(attribution_token)

    async def cancel(
        self,
        db: AsyncSession,
        *,
        run_id: uuid.UUID,
        actor_id: uuid.UUID,
        reason: str,
    ) -> AgentRun:
        return await cancel_agent_run(
            db,
            run_id=run_id,
            actor_id=actor_id,
            reason=reason,
        )

    async def prepare_start(
        self,
        db: AsyncSession,
        *,
        knowledge_base_id: uuid.UUID,
        workspace_id: uuid.UUID,
        actor_id: uuid.UUID,
        question: str,
        ensure_write_access: Callable[[], Awaitable[None]],
        conversation_context: list[dict[str, Any]] | None = None,
        source_conversation_id: uuid.UUID | None = None,
        create_source_conversation: Callable[[], Awaitable[uuid.UUID]] | None = None,
        routing_mode: str = "explicit",
        routing_reason: str = "legacy_explicit_task",
        allow_write: bool = True,
        defer_write_permission_until_approval: bool = False,
        demo_session_id: str | None = None,
        expires_at: datetime | None = None,
        execution_mode: str = "normal",
    ) -> AgentRunStreamHandle:
        try:
            preparation = await prepare_agent_run(
                db,
                knowledge_base_id=knowledge_base_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                question=question,
                get_settings_handler=self.dependencies.get_settings,
                resolve_settings_handler=self.dependencies.resolve_settings,
                load_memories_handler=self.dependencies.load_memories,
                planner_handler=self.dependencies.planner,
                create_record_handler=self.dependencies.create_record,
                audit_handler=self.dependencies.audit,
                preflight_user_budget_handler=self.dependencies.preflight_user_budget,
                conversation_context=conversation_context,
                source_conversation_id=source_conversation_id,
                create_source_conversation=create_source_conversation,
                routing_mode=routing_mode,
                routing_reason=routing_reason,
                demo_session_id=demo_session_id,
                expires_at=expires_at,
                execution_mode=execution_mode,
            )
        except AgentRunPlanningCancelled as exc:
            if exc.run is not None:
                self._schedule_disconnect_cleanup(run_id=exc.run.id, actor_id=actor_id)
            raise

        if preparation.clarification_message:
            return AgentRunStreamHandle(
                db=db, knowledge_base_id=knowledge_base_id, workspace_id=workspace_id,
                actor_id=actor_id, question=question, plan=None,
                runtime_settings=preparation.runtime_settings, run=None,
                budget_state=preparation.budget_state,
                clarification_message=preparation.clarification_message,
            )
        assert preparation.plan is not None
        safe_plan = restrict_agent_plan(preparation.plan, question=question, allow_write=allow_write)
        if safe_plan is not preparation.plan:
            preparation = replace(preparation, plan=safe_plan)

        if (
            execution_mode != "simulated"
            and not defer_write_permission_until_approval
            and any(is_write_tool(step.tool) for step in preparation.plan.steps)
        ):
            try:
                await ensure_write_access()
            except AgentRunWritePermissionRequired:
                if preparation.existing_run is not None:
                    await fail_agent_run_write_permission(
                        db,
                        run=preparation.existing_run,
                        actor_id=actor_id,
                    )
                raise

        return AgentRunStreamHandle(
            db=db,
            knowledge_base_id=knowledge_base_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            question=question,
            plan=preparation.plan,
            runtime_settings=preparation.runtime_settings,
            run=preparation.existing_run,
            budget_state=preparation.budget_state,
            memories=preparation.memories,
        )

    async def _cancel_disconnected_run(
        self, *, run_id: uuid.UUID, actor_id: uuid.UUID
    ) -> None:
        async with self.dependencies.session_factory() as cleanup_db:
            try:
                run = await self.cancel(
                    cleanup_db,
                    run_id=run_id,
                    actor_id=actor_id,
                    reason="client_disconnected",
                )
            except AgentRunError as exc:
                if str(exc) not in {
                    "approval_decision_required",
                    "agent_run_not_cancellable",
                    "agent_run_not_found",
                }:
                    raise
                run = await cleanup_db.get(AgentRun, run_id)
            if run is not None:
                await sync_task_message(cleanup_db, run=run)

    def _schedule_disconnect_cleanup(
        self, *, run_id: uuid.UUID, actor_id: uuid.UUID
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(
            self._cancel_disconnected_run(run_id=run_id, actor_id=actor_id)
        )
        self._cleanup_tasks.add(task)

        def finished(completed: asyncio.Task[None]) -> None:
            self._cleanup_tasks.discard(completed)
            if completed.cancelled():
                logger.error("Agent disconnect cleanup was cancelled for run %s", run_id)
                return
            error = completed.exception()
            if error is not None:
                logger.error(
                    "Agent disconnect cleanup failed for run %s",
                    run_id,
                    exc_info=(type(error), error, error.__traceback__),
                )

        task.add_done_callback(finished)
        return task

    async def stream(
        self, handle: AgentRunStreamHandle
    ) -> AsyncIterator[AgentRunEvent]:
        if handle.clarification_message:
            yield {"type": "clarification_required", "kind": "missing_entity",
                   "message": handle.clarification_message, "needs": "entity_name", "options": []}
            return
        assert handle.plan is not None
        events: asyncio.Queue[AgentRunEvent | None] = asyncio.Queue()
        run_id = handle.run.id if handle.run is not None else None

        async def publish(event: AgentRunEvent) -> None:
            await events.put(event)

        async def execute() -> None:
            try:
                await self._start(
                    handle.db,
                    knowledge_base_id=handle.knowledge_base_id,
                    workspace_id=handle.workspace_id,
                    actor_id=handle.actor_id,
                    question=handle.question,
                    plan=handle.plan,
                    runtime_settings=handle.runtime_settings,
                    run=handle.run,
                    publish_event=publish,
                    budget_state=handle.budget_state,
                    memories=handle.memories,
                )
            except asyncio.CancelledError:
                raise
            except AgentRunError:
                pass
            finally:
                await events.put(None)

        task: asyncio.Task[None] | None = None
        try:
            if handle.budget_state.get("state") == "fallback":
                yield {
                    "type": "budget_degraded",
                    "budget": public_budget_state(handle.budget_state),
                }

            task = asyncio.create_task(execute())
            while True:
                event = await events.get()
                if event is None:
                    break
                yield event
        finally:
            # The first budget event can be closed before execute() starts.
            disconnected = task is None or not task.done()
            if disconnected and task is not None:
                task.cancel()
            # Even joining an already completed task is a cancellation point.
            # Finish both execution cleanup and timeline persistence under the
            # shield used for a disconnected response's database release.
            with CancelScope(shield=True):
                try:
                    if task is not None:
                        await asyncio.gather(task, return_exceptions=True)
                finally:
                    if disconnected:
                        try:
                            if isinstance(handle.db, AsyncSession):
                                # Cleanup needs the persisted aggregate and a
                                # connection released by the cancelled task.
                                await handle.db.close()
                        finally:
                            if run_id is not None:
                                self._schedule_disconnect_cleanup(
                                    run_id=run_id,
                                    actor_id=handle.actor_id,
                                )
                    elif handle.run is not None:
                        # Disconnect cleanup owns its reloaded run's message;
                        # normal completion can use this task's committed run.
                        try:
                            await sync_task_message(handle.db, run=handle.run)
                        except Exception:  # noqa: BLE001 - SSE must not hide run state
                            logger.exception("Failed to refresh task timeline message")


@dataclass(frozen=True)
class AgentRunPreparation:
    plan: AgentPlan | None
    runtime_settings: dict[str, Any]
    budget_state: dict[str, Any]
    existing_run: AgentRun | None
    clarification_message: str | None = None
    memories: tuple[dict[str, Any], ...] = ()


def default_agent_run_coordinator() -> AgentRunCoordinator:
    return AgentRunCoordinator(
        AgentRunDependencies(
            get_settings=get_effective_settings,
            resolve_settings=resolve_workspace_runtime_settings,
            load_memories=active_memory_context,
            planner=plan_agent_task,
            create_record=create_agent_run_record,
            audit=record_audit_log,
            preflight_user_budget=preflight_user_budget,
            ticket_adapter_factory=get_ticket_adapter,
            session_factory=SessionLocal,
        )
    )


async def prepare_agent_run(
    db: AsyncSession,
    *,
    knowledge_base_id: uuid.UUID,
    workspace_id: uuid.UUID,
    actor_id: uuid.UUID,
    question: str,
    get_settings_handler: Callable[..., Awaitable[dict[str, Any]]],
    resolve_settings_handler: Callable[..., Awaitable[tuple[dict[str, Any], dict[str, Any]]]],
    load_memories_handler: Callable[..., Awaitable[list[dict[str, Any]]]],
    planner_handler: Callable[..., Awaitable[AgentPlan]],
    create_record_handler: Callable[..., Awaitable[AgentRun]],
    audit_handler: Callable[..., Awaitable[Any]],
    preflight_user_budget_handler: Callable[..., Awaitable[None]] = preflight_user_budget,
    conversation_context: list[dict[str, Any]] | None = None,
    source_conversation_id: uuid.UUID | None = None,
    create_source_conversation: Callable[[], Awaitable[uuid.UUID]] | None = None,
    routing_mode: str = "explicit",
    routing_reason: str = "legacy_explicit_task",
    demo_session_id: str | None = None,
    expires_at: datetime | None = None,
    execution_mode: str = "normal",
) -> AgentRunPreparation:
    """Own the planning checkpoints before an SSE response is opened."""

    base_settings = await get_settings_handler(db)
    runtime_settings, budget_state = await resolve_settings_handler(
        db, workspace_id, base_settings
    )
    if execution_mode == "simulated":
        runtime_settings = demo_runtime_settings(runtime_settings)
    if budget_state["state"] in {"circuit_open", "fallback_unavailable"}:
        await audit_handler(
            db,
            actor_id=actor_id,
            action="workspace.budget_circuit_open",
            resource_type="workspace",
            resource_id=workspace_id,
            metadata=budget_state,
            commit=False,
        )
        await db.commit()
        raise AgentRunPreparationError("workspace_budget_circuit_open")
    if budget_state["state"] == "fallback":
        await audit_handler(
            db,
            actor_id=actor_id,
            action="workspace.budget_degraded",
            resource_type="workspace",
            resource_id=workspace_id,
            metadata=budget_state,
            commit=False,
        )
        await db.commit()

    if execution_mode == "simulated":
        memories = []
    else:
        memory_request_key = f"plan:{uuid.uuid4()}"
        attribution_token = set_cost_attribution(
            CostAttribution(
                workspace_id=workspace_id,
                user_id=actor_id,
                request_id=memory_request_key,
                logical_request_key=memory_request_key,
            )
        )
        try:
            load_kwargs: dict[str, Any] = {
                "user_id": actor_id,
                "workspace_id": workspace_id,
                "question": question,
                "history": conversation_context,
            }
            if load_memories_handler is active_memory_context and runtime_settings:
                load_kwargs["runtime_settings"] = runtime_settings
                load_kwargs["budget_state"] = budget_state
            memories = await load_memories_handler(db, **load_kwargs)
        except Exception as exc:
            await db.rollback()
            logger.warning("Agent memory context load failed: %s", type(exc).__name__)
            memories = []
        finally:
            reset_cost_attribution(attribution_token)

    # Planning itself calls the generation model. Do this check before creating
    # either timeline or task state. Settings/memory reads must first release
    # their connection so the owned budget transaction can use the same pool.
    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.commit()
    clarification = memory_clarification(question, memories, conversation_context)
    if clarification:
        return AgentRunPreparation(plan=None, runtime_settings=runtime_settings,
                                   budget_state=budget_state, existing_run=None,
                                   clarification_message=clarification)
    await preflight_user_budget_handler(db, actor_id)

    if source_conversation_id is None and create_source_conversation is not None:
        source_conversation_id = await create_source_conversation()

    existing_run: AgentRun | None = None
    if hasattr(db, "commit"):
        existing_run = await create_record_handler(
            db,
            knowledge_base_id=knowledge_base_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            question=question,
        )
        existing_run.source_conversation_id = source_conversation_id
        existing_run.routing_mode = routing_mode
        existing_run.routing_reason = routing_reason
        existing_run.demo_session_id = demo_session_id
        existing_run.expires_at = expires_at
        existing_run.execution_mode = execution_mode
        # Parent run must be durable before planner cost attribution writes.
        await db.commit()

    run_key = (
        str(existing_run.id) if existing_run is not None else f"plan:{uuid.uuid4()}"
    )
    attribution_token = set_cost_attribution(
        CostAttribution(
            workspace_id=workspace_id,
            user_id=actor_id,
            agent_run_id=existing_run.id if existing_run is not None else None,
            request_id=run_key,
            logical_request_key=run_key,
        )
    )
    try:
        plan = await planner_handler(
            sanitize_prompt_input(question),
            runtime_settings=runtime_settings,
            memories=memories,
            conversation_context=conversation_context,
        )
    except asyncio.CancelledError as exc:
        raise AgentRunPlanningCancelled(existing_run) from exc
    except ModelBudgetExceededError as exc:
        if existing_run is not None:
            existing_run.status = "failed"
            existing_run.error = getattr(exc, "code", "model_budget_exhausted")
            await db.commit()
        raise
    except Exception:
        if existing_run is not None:
            existing_run.status = "failed"
            existing_run.error = "planning_failed"
            await db.commit()
        raise
    finally:
        reset_cost_attribution(attribution_token)

    return AgentRunPreparation(
        plan=plan,
        runtime_settings=runtime_settings,
        budget_state=budget_state,
        existing_run=existing_run,
        memories=tuple(memories),
    )


async def fail_unexpected_agent_execution(
    db: AsyncSession,
    *,
    run: AgentRun | None,
    publish_event: "EventPublisher",
) -> None:
    """Converge an uncaught streaming failure before closing the SSE stream."""
    run_id = run.id if run is not None else None
    await db.rollback()
    if run_id is None:
        return
    run = await db.scalar(
        select(AgentRun)
        .options(selectinload(AgentRun.steps))
        .where(AgentRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        return
    _clear_execution_payloads(run)
    run.status = "failed"
    run.error = "agent_execution_failed"
    await db.commit()
    await publish_event(
        {
            "type": "error",
            "code": "agent_execution_failed",
            "message": "Agent 执行异常",
        }
    )
    await publish_event({"type": "done", "run_id": str(run.id), "status": run.status})


async def _emit(publish_event: EventPublisher | None, payload: dict[str, Any]) -> None:
    """将可展示的状态变更交给 API 层；持久化仍是唯一事实来源。"""

    if publish_event is not None:
        await publish_event(payload)


def _summary(run: AgentRun, *, write_outcome: str | None = None) -> dict[str, Any]:
    steps = sorted(run.steps, key=lambda step: step.sequence)
    summary = {
        "status": run.status,
        "steps": [{"sequence": step.sequence, "tool": step.tool_name, "status": step.status}
                  for step in steps],
    }
    prefix = "模拟任务" if run.execution_mode == "simulated" else "任务"
    if write_outcome is None:
        write_outcome = (getattr(run, "result", None) or {}).get("write_outcome")
    if write_outcome:
        summary["write_outcome"] = write_outcome

    if run.status == "completed" and len(steps) == 1 and steps[0].tool_name == "search_knowledge":
        step = steps[0]
        if step.status == "completed":
            summary.update({k: v for k, v in (step.result or {}).items() if k != "_timing"})
            if summary.get("answer"):
                return summary

    tickets: dict[str, str] = {}
    knowledge = []
    for step in steps:
        if step.status != "completed":
            continue
        result = step.result or {}
        if step.tool_name == "search_knowledge":
            if result.get("delivery_outcome") in {"answer", "refusal"} and result.get("answer"):
                knowledge.append(result["answer"])
            continue
        if step.tool_name not in {"get_ticket", "create_ticket", "update_ticket"}:
            continue
        ticket = result.get("ticket")
        if isinstance(ticket, dict) and ticket.get("key"):
            key = str(ticket["key"])
            status = str(ticket.get("status") or "未知")
            label = {"open": "待处理", "in_progress": "处理中", "resolved": "已解决"}.get(status, status)
            title = str(ticket.get("summary") or "").strip()[:160]
            text = f"工单 {key}" + (f"（{title}）" if title else "") + f"：状态 {label}（{status}）"
            if ticket.get("priority"):
                text += f"，优先级 {ticket['priority']}"
            if ticket.get("assignee"):
                text += f"，处理人 {ticket['assignee']}"
            tickets[key] = text + "。"
        elif result.get("found") is False and (key := (step.arguments or {}).get("ticket_key")):
            tickets[key] = f"未找到工单 {key}。"
    if run.status == "completed":
        status_text = f"{prefix}已完成。"
        if len(tickets) == 1:
            summary["ticket_key"] = next(iter(tickets))
    elif run.status == "awaiting_approval":
        status_text = (f"{prefix}上次写入经对账确认未发生，新的申请已提交审批。"
                       if write_outcome == "reconciled_not_found" else f"{prefix}已提交审批。")
    elif run.status == "failed":
        if write_outcome == "indeterminate":
            status_text = "工单写入结果尚未确认，请勿重复提交。请等待管理员对账。"
        elif write_outcome == "reconciled_succeeded":
            status_text = "对账已确认工单写入生效。原任务未继续执行，请勿重复提交。"
        elif write_outcome == "reconciled_not_found":
            status_text = "对账确认工单未写入。"
        elif run.error in {"tool_timeout", "tool_failed"}:
            status_text = "查询超时，未能确认查询结果。" if run.error == "tool_timeout" else "查询工具失败，未能取得结果。"
        elif run.error == "tool_policy_denied":
            status_text = "任务未通过工具安全检查，未执行本次写入。"
        else:
            status_text = f"{prefix}未完成。"
    else:
        return summary
    summary["answer"] = "\n".join([status_text, *knowledge, *tickets.values()])
    return summary


def _task_message_content(run: AgentRun) -> str:
    """Keep the timeline summary human-readable; details stay in Inspector."""
    prefix = "模拟任务" if run.execution_mode == "simulated" else "任务"
    if run.status in {"completed", "awaiting_approval", "failed"}:
        result = getattr(run, "result", None) or {}
        if result.get("status", run.status) == run.status and (answer := str(result.get("answer") or "").strip()):
            return answer
        if run.status == "completed":
            if ticket_key := str(result.get("ticket_key") or "").strip():
                return f"{prefix}已完成，结果为 {ticket_key}。"
            return f"{prefix}已完成。"
    return {
        "planning": f"{prefix}正在规划。",
        "running": f"{prefix}正在处理。",
        "awaiting_approval": f"{prefix}已提交审批。",
        "denied": f"{prefix}已被拒绝。",
        "cancelled": f"{prefix}已停止。",
    }.get(run.status, f"{prefix}未完成。")


async def attach_task_messages(
    db: AsyncSession,
    *,
    run: AgentRun,
    conversation_id: uuid.UUID,
) -> None:
    """Create exactly one user/assistant task pair for a durable AgentRun.

    ``agent_run_id`` is intentionally attached only to the assistant Message;
    its unique constraint makes retried SSE setup idempotent while the adjacent
    user task message remains a normal timeline entry.
    """
    assistant = await db.scalar(
        select(Message).where(Message.agent_run_id == run.id)
    )
    if assistant is None:
        db.add(
            Message(
                conversation_id=conversation_id,
                role="user",
                message_kind="task",
                content=run.input,
            )
        )
        assistant = Message(
            conversation_id=conversation_id,
            role="assistant",
            message_kind="task",
            agent_run_id=run.id,
            content=_task_message_content(run),
        )
        db.add(assistant)
    else:
        assistant.conversation_id = conversation_id
        assistant.message_kind = "task"
        assistant.content = _task_message_content(run)
    run.source_conversation_id = conversation_id
    await db.commit()


async def update_task_message(db: AsyncSession, *, run: AgentRun) -> bool:
    """Update the linked message within the caller’s transaction."""
    assistant = await db.scalar(
        select(Message).where(Message.agent_run_id == run.id).with_for_update()
    )
    if assistant is None:
        return False
    assistant.content = _task_message_content(run)
    assistant.message_kind = "task"
    return True


async def sync_task_message(db: AsyncSession, *, run: AgentRun) -> None:
    if await update_task_message(db, run=run):
        await db.commit()


async def refresh_reconciled_task(db: AsyncSession, *, run: AgentRun, state: str) -> None:
    outcome = {
        "succeeded": "reconciled_succeeded",
        "not_found": "reconciled_not_found",
        "indeterminate": "indeterminate",
    }[state]
    run.result = _summary(run, write_outcome=outcome)
    if run.source_conversation_id is not None:
        await update_task_message(db, run=run)


async def _record(
    db: AsyncSession,
    *,
    actor_id: uuid.UUID,
    action: str,
    run: AgentRun,
    metadata: dict[str, Any] | None = None,
) -> None:
    await record_audit_log(
        db,
        actor_id=actor_id,
        action=action,
        resource_type="agent_run",
        resource_id=run.id,
        metadata=sanitize_tool_data(metadata or {}),
        commit=False,
    )


async def _lock_approval_permission_scope(
    db: AsyncSession,
    knowledge_base_id: uuid.UUID,
) -> None:
    """Serialize approval authorization with KB permission mutations.

    Grant/revoke/member-removal flows all take the KnowledgeBase row lock
    before changing Permission rows.  The approval path uses the same lock
    before its live write gate and releases it only when the execution lease
    commit completes.  Test doubles intentionally skip the database lock.
    """

    if not isinstance(db, AsyncSession):
        return
    await db.get(KnowledgeBase, knowledge_base_id, with_for_update=True)


async def _lock_pending_failure_target(
    db: AsyncSession,
    *,
    run: AgentRun,
    approval_id: uuid.UUID | None,
) -> tuple[AgentRun, bool]:
    """Refresh a failure target without overwriting a concurrent terminal state."""

    if not isinstance(db, AsyncSession) or approval_id is None:
        return run, True
    # Keep the same Run -> Approval order as cancellation/reaper paths. The
    # caller may hold a stale aggregate from before another approval request.
    locked_run = await db.scalar(
        select(AgentRun)
        .options(
            selectinload(AgentRun.steps),
            selectinload(AgentRun.approvals),
        )
        .where(AgentRun.id == run.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_run is None:
        await db.commit()
        return run, False
    locked_approval = await db.scalar(
        select(Approval)
        .where(Approval.id == approval_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_approval is None or locked_approval.status != "pending":
        await db.commit()
        return locked_run, False
    return locked_run, True


async def create_agent_run_record(
    db: AsyncSession,
    *,
    knowledge_base_id: uuid.UUID,
    workspace_id: uuid.UUID | None,
    actor_id: uuid.UUID,
    question: str,
) -> AgentRun:
    """Persist the run before planning so every model charge has a stable owner."""
    run = AgentRun(
        knowledge_base_id=knowledge_base_id,
        workspace_id=workspace_id,
        user_id=actor_id,
        input=sanitize_tool_data(question),
        status="planning",
        trace_id=str(uuid.uuid4()),
        result={},
        steps=[],
        approvals=[],
    )
    db.add(run)
    await db.flush()
    await _record(db, actor_id=actor_id, action="agent.run_planning", run=run)
    return run


async def fail_agent_run_write_permission(
    db: AsyncSession,
    *,
    run: AgentRun,
    actor_id: uuid.UUID,
    approval_id: uuid.UUID | None = None,
) -> AgentRun:
    """权限在审批前被撤销时，关闭待审批状态并销毁写入载荷。"""

    run, should_fail = await _lock_pending_failure_target(
        db, run=run, approval_id=approval_id
    )
    if not should_fail:
        return run

    _clear_execution_payloads(run)
    for step in run.steps:
        if step.status in {"planned", "awaiting_approval"}:
            step.status = "failed"
            step.error = "agent_write_permission_required"
    for approval in run.approvals:
        if approval.status == "pending":
            approval.status = "failed"
            approval.decided_by = actor_id
            approval.decided_at = datetime.now(timezone.utc)
            await _reconcile_prepared_operation(
                db, approval.id, note="approval_write_permission_revoked_no_external_write"
            )
    run.status = "failed"
    run.error = "agent_write_permission_required"
    run.result = _summary(run)
    await _record(
        db,
        actor_id=actor_id,
        action="agent.write_permission_revoked",
        run=run,
    )
    await _record(
        db,
        actor_id=actor_id,
        action="agent.approval_failed",
        run=run,
        metadata={"approval_id": str(approval_id) if approval_id else None, "reason": "agent_write_permission_required"},
    )
    await db.commit()
    return run


async def fail_agent_run_budget_exceeded(
    db: AsyncSession,
    *,
    run: AgentRun,
    actor_id: uuid.UUID,
    approval_id: uuid.UUID | None = None,
) -> AgentRun:
    """批准时用户额度已耗尽：关闭待审批状态并销毁写入载荷，不执行写工具。"""

    run, should_fail = await _lock_pending_failure_target(
        db, run=run, approval_id=approval_id
    )
    if not should_fail:
        return run

    _clear_execution_payloads(run)
    for step in run.steps:
        if step.status in {"planned", "awaiting_approval"}:
            step.status = "failed"
            step.error = "budget_exceeded"
    for approval in run.approvals:
        if approval.status == "pending":
            approval.status = "failed"
            approval.decided_by = actor_id
            approval.decided_at = datetime.now(timezone.utc)
            await _reconcile_prepared_operation(
                db, approval.id, note="approval_budget_exceeded_no_external_write"
            )
    run.status = "failed"
    run.error = "budget_exceeded"
    run.result = _summary(run)
    await _record(
        db,
        actor_id=actor_id,
        action="agent.approval_budget_exceeded",
        run=run,
    )
    await _record(
        db,
        actor_id=actor_id,
        action="agent.approval_failed",
        run=run,
        metadata={"approval_id": str(approval_id) if approval_id else None, "reason": "budget_exceeded"},
    )
    await db.commit()
    return run


async def cancel_agent_run(
    db: AsyncSession,
    *,
    run_id: uuid.UUID,
    actor_id: uuid.UUID,
    reason: str,
) -> AgentRun:
    """Atomically converge an active run to ``cancelled``.

    The row lock makes repeated user cancellation and stream-disconnect cleanup
    idempotent. Approval waits remain a separate decision flow and therefore
    cannot be bypassed through cancellation.
    """

    run = await db.scalar(
        select(AgentRun)
        .options(selectinload(AgentRun.steps), selectinload(AgentRun.approvals))
        .where(AgentRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise AgentRunError("agent_run_not_found")
    if run.status == "cancelled":
        await db.commit()
        return run
    if run.status == "awaiting_approval":
        # finding-02: 允许发起人主动撤销等待中的审批，避免用户被永久卡住。
        # 审批仍未被执决策，取消只是撤回发起请求，不构成绕过审批。
        if actor_id != run.user_id:
            await db.rollback()
            raise AgentRunError("agent_run_not_cancellable")
        return await _cancel_awaiting_approval(
            db, run=run, actor_id=actor_id, reason=reason
        )
    if run.status not in {"planning", "running"}:
        await db.rollback()
        raise AgentRunError("agent_run_not_cancellable")

    _clear_execution_payloads(run)
    for step in run.steps:
        if step.status not in {"completed", "failed", "rejected", "cancelled"}:
            step.status = "cancelled"
            step.error = None
    for approval in run.approvals:
        if approval.status == "pending":
            approval.status = "cancelled"
            approval.decided_by = actor_id
            approval.decided_at = datetime.now(timezone.utc)
            await _reconcile_prepared_operation(
                db, approval.id, note="approval_withdrawn_no_external_write"
            )
    run.status = "cancelled"
    run.error = None
    run.result = _summary(run)
    await _record(
        db,
        actor_id=actor_id,
        action="agent.run_cancelled",
        run=run,
        metadata={"reason": reason},
    )
    await db.commit()
    return run


async def _cancel_awaiting_approval(
    db: AsyncSession,
    *,
    run: AgentRun,
    actor_id: uuid.UUID,
    reason: str,
) -> AgentRun:
    """Cancel a run that is waiting on an undecided approval.

    The requester withdraws their own write request; pending approvals are
    marked ``cancelled`` so they can no longer be decided. This is a strict
    subset of the ordinary cancellation path and does not bypass governance.
    """
    # ``approve_agent_run`` holds the same Run -> Approval lock order while it
    # claims an external write.  Re-lock the approvals after the Run lock so a
    # requester cannot observe the stale ``awaiting_approval`` aggregate while
    # an approval is already executing.  Once an adapter call has started,
    # cancellation must fail closed: the external system may already have
    # accepted an irreversible write.
    approvals = list(
        await db.scalars(
            select(Approval)
            .where(Approval.agent_run_id == run.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if any(approval.status == "executing" for approval in approvals):
        await db.rollback()
        raise AgentRunError("agent_run_not_cancellable")

    _clear_execution_payloads(run)
    for step in run.steps:
        if step.status not in {"completed", "failed", "rejected", "cancelled"}:
            step.status = "cancelled"
            step.error = None
    for approval in approvals:
        if approval.status == "pending":
            approval.status = "cancelled"
            approval.decided_by = actor_id
            approval.decided_at = datetime.now(timezone.utc)
            await _reconcile_prepared_operation(
                db, approval.id, note="approval_withdrawn_no_external_write"
            )
    run.status = "cancelled"
    run.error = None
    run.result = _summary(run)
    await _record(
        db,
        actor_id=actor_id,
        action="agent.run_cancelled",
        run=run,
        metadata={"reason": reason, "withdrawn_approval": True},
    )
    await db.commit()
    return run


async def cleanup_expired_approvals(db: AsyncSession) -> dict[str, int]:
    """Reaper: mark pending approvals past their TTL as expired and cancel their runs.

    Mirrors ``cleanup_expired_demo_data`` so an approval left undecided for longer
    than ``settings.approval_ttl_hours`` cannot linger forever. The run is moved to
    ``cancelled`` so the requester is not stuck; the approval is recorded as
    ``expired`` and can no longer be decided.
    """
    now = datetime.now(timezone.utc)
    count = 0
    if not isinstance(db, AsyncSession):
        # Keep lightweight test doubles on the original in-memory path.
        expired = await db.scalars(
            select(Approval).where(
                Approval.status == "pending",
                Approval.expires_at.is_not(None),
                Approval.expires_at <= now,
            )
        )
        for approval in expired:
            approval.status = "expired"
            run = approval.run
            if run is not None and run.status == "awaiting_approval":
                run.status = "cancelled"
                run.error = None
                run.result = _summary(run)
                for step in run.steps:
                    if step.status == "awaiting_approval":
                        step.status = "cancelled"
            await _reconcile_prepared_operation(
                db, approval.id, note="approval_reaped_expired_no_external_write"
            )
            count += 1
    else:
        # Do not hold an Approval lock while acquiring the Run lock: failure
        # cleanup and cancellation use Run -> Approval, so reaper candidates
        # are collected without locks and re-checked in that same order.
        candidates = (
            await db.execute(
                select(Approval.id, Approval.agent_run_id).where(
                    Approval.status == "pending",
                    Approval.expires_at.is_not(None),
                    Approval.expires_at <= now,
                )
            )
        ).all()
        for approval_id, run_id in candidates:
            candidate_run = await db.get(AgentRun, run_id)
            if candidate_run is None:
                continue
            run, should_expire = await _lock_pending_failure_target(
                db, run=candidate_run, approval_id=approval_id
            )
            if not should_expire:
                continue
            approval = next(
                (item for item in run.approvals if item.id == approval_id), None
            )
            if (
                approval is None
                or approval.status != "pending"
                or approval.expires_at is None
                or approval.expires_at > now
            ):
                await db.commit()
                continue
            approval.status = "expired"
            if run.status == "awaiting_approval":
                run.status = "cancelled"
                run.error = None
                run.result = _summary(run)
                for step in run.steps:
                    if step.status == "awaiting_approval":
                        step.status = "cancelled"
            await _reconcile_prepared_operation(
                db, approval.id, note="approval_reaped_expired_no_external_write"
            )
            count += 1
    await db.commit()
    return {"expired_approvals": count}


async def _run_was_cancelled(db: AsyncSession, run: AgentRun) -> bool:
    """Observe cancellation committed by another request without flushing work."""

    if not isinstance(db, AsyncSession):
        return run.status == "cancelled"
    with db.no_autoflush:
        persisted_status = await db.scalar(
            select(AgentRun.status).where(AgentRun.id == run.id)
        )
    if persisted_status != "cancelled":
        return False
    # Discard any tool result that completed after the cancellation request.
    await db.rollback()
    run.status = "cancelled"
    run.error = None
    return True


async def _recover_run_after_read_failure(
    db: AsyncSession,
    *,
    run: AgentRun,
    step: AgentStep,
) -> tuple[AgentRun, AgentStep]:
    """Restore a usable transaction after an interrupted database-backed tool.

    Cancelling an asyncpg statement invalidates its SQLAlchemy transaction.  Run
    state is committed before tool I/O, so rolling back here is safe; the locked
    reload also prevents a late timeout from overwriting a concurrent cancel.
    """

    if not isinstance(db, AsyncSession):
        return run, step

    run_id = run.id
    step_id = step.id
    await db.rollback()
    recovered = await db.scalar(
        select(AgentRun)
        .options(selectinload(AgentRun.steps), selectinload(AgentRun.approvals))
        .where(AgentRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if recovered is None:
        raise AgentRunError("agent_run_not_found")
    recovered_step = next(
        (candidate for candidate in recovered.steps if candidate.id == step_id),
        None,
    )
    if recovered_step is None:
        raise AgentRunError("agent_step_not_found")
    return recovered, recovered_step


async def _search_knowledge(
    db: AsyncSession,
    *,
    run: AgentRun,
    step: AgentStep,
    runtime_settings: dict[str, Any] | None,
    publish_event: EventPublisher | None,
    memories: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    values = dict(runtime_settings or {})
    top_k = int(step.arguments["top_k"])
    values["max_generation_context_chunks"] = min(
        top_k, int(values.get("max_generation_context_chunks", settings.max_generation_context_chunks))
    )
    engine = RagExecutionEngine(
        dependencies=RagExecutionDependencies(retrieve_many=partial(retrieve_many, top_k=top_k))
    )
    # Forward only arbitrated personal presentation preferences; facts were already
    # handled at planning time and must never override KB evidence here.
    preference_memories = [
        m for m in (memories or []) if m.get("memory_type") == "preference"
    ]
    evaluation = _evaluation_knowledge.get()
    scope = evaluation[0] if evaluation else None
    if scope is not None and (run.knowledge_base_id != scope.fixture_kb_id
                              or scope.source_kb_id == scope.fixture_kb_id):
        raise AgentRunError("evaluation_knowledge_scope_mismatch")
    request = RagExecutionRequest(
        db=db,
        question=str(step.arguments["query"]),
        kb_ids=[scope.source_kb_id if scope else run.knowledge_base_id],
        history=[],
        memories=preference_memories,
        runtime_settings=values,
    )
    completed = None
    timeout = float(values.get("agent_knowledge_timeout_seconds", settings.agent_knowledge_timeout_seconds))
    with ExitStack() as stack:
        if scope:
            from app.retrieval.applicability import use_business_date
            from app.retrieval.snapshot_scope import use_snapshot_versions

            stack.enter_context(use_snapshot_versions(scope.version_ids))
            stack.enter_context(use_business_date(scope.business_date))
        async with asyncio.timeout(timeout), aclosing(engine.stream(request)) as events:
            async for event in events:
                if isinstance(event, RagDelta):
                    await _emit(publish_event, {
                        "type": "delta", "run_id": str(run.id), "step_id": str(step.id),
                        "delta": event.delta, "provisional": event.provisional,
                    })
                elif isinstance(event, RagCorrectionStart):
                    await _emit(publish_event, {
                        "type": "correction_start", "run_id": str(run.id),
                        "step_id": str(step.id), "reason": event.reason,
                    })
                elif isinstance(event, RagCompleted):
                    completed = event
                    if evaluation is not None:
                        evaluation[1].extend(event.execution.get("invocations", []))
    if completed is None or not completed.answer.strip():
        raise AgentRunError("knowledge_answer_unavailable")
    verification = completed.verification
    if verification.reason in {"verifier_unavailable", "generation_failed", "call_limit_reached"}:
        raise AgentRunError(verification.reason)
    delivery_outcome = None
    if verification.status in {"supported", "partial"}:
        delivery_outcome = "answer"
    elif verification.status == "unsupported" and verification.reason != "entity_clarification_required":
        delivery_outcome = "refusal"
    retrieved_docs: dict[str, dict[str, Any]] = {}
    for item in completed.candidates:
        doc_key = str(item.document_id)
        entry = retrieved_docs.get(doc_key)
        if entry is None:
            if len(retrieved_docs) >= 5:
                continue
            entry = {"document_id": doc_key, "headings": []}
            retrieved_docs[doc_key] = entry
        heading = (item.heading_path or "").strip()
        if heading and heading not in entry["headings"] and len(entry["headings"]) < 3:
            entry["headings"].append(heading)

    return sanitize_tool_data({
        "answer": completed.answer,
        "delivery_outcome": delivery_outcome,
        "verification_status": verification.status,
        "verification_reason": verification.reason,
        "coverage": verification.coverage,
        "retrieved_documents": list(retrieved_docs.values()),
        "citations": [
            {"chunk_id": str(item.chunk_id), "heading_path": item.heading_path,
             "snippet": item.content[:300], "score": item.score}
            for item in verification.citations
        ],
    })


async def _execute_read_step(
    db: AsyncSession,
    *,
    run: AgentRun,
    step: AgentStep,
    runtime_settings: dict[str, Any] | None,
    ticket_adapter: TicketAdapter,
    publish_event: EventPublisher | None = None,
    memories: list[dict[str, Any]] | None = None,
) -> None:
    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.commit()
    args = step.arguments
    started = time.perf_counter()
    outcome = "completed"
    context_token = bind_context(
        trace_id=run.trace_id,
        agent_run_id=run.id,
        knowledge_base_id=run.knowledge_base_id,
    )
    try:
        if step.tool_name == "search_knowledge":
            step.result = await _search_knowledge(
                db, run=run, step=step, runtime_settings=runtime_settings,
                publish_event=publish_event, memories=memories,
            )
        elif step.tool_name == "get_ticket":
            ticket = await asyncio.wait_for(
                ticket_adapter.get_ticket(
                    db=db,
                    knowledge_base_id=run.knowledge_base_id,
                    ticket_key=str(args["ticket_key"]),
                ),
                timeout=float(runtime_settings.get("agent_tool_timeout_seconds", 10))
                if runtime_settings
                else 10,
            )
            step.result = sanitize_tool_data({"ticket": ticket, "found": ticket is not None})
        else:
            raise AgentRunError("unsupported_read_tool")
        step.status = "completed"
    except TimeoutError:
        outcome = "timeout"
        step.status = "failed"
        step.error = "tool_timeout"
        raise AgentRunError("tool_timeout") from None
    except ModelBudgetExceededError as exc:
        outcome = "budget_circuit"
        error_code = getattr(exc, "code", "model_budget_exhausted")
        step.status = "failed"
        step.error = error_code
        raise AgentRunError(error_code) from exc
    except AgentRunError as exc:
        outcome = "failed"
        step.status = "failed"
        step.error = str(exc)
        raise
    except Exception as exc:
        outcome = "failed"
        step.status = "failed"
        step.error = "tool_failed"
        raise AgentRunError("tool_failed") from exc
    finally:
        duration_ms = max(0, int((time.perf_counter() - started) * 1000))
        if isinstance(step.result, dict):
            step.result = {**step.result, "_timing": {"duration_ms": duration_ms}}
        else:
            step.result = {"_timing": {"duration_ms": duration_ms}}
        observe_tool(
            tool=step.tool_name,
            mode="read",
            outcome=outcome,
            duration_seconds=duration_ms / 1000.0,
        )
        reset_context(context_token)


def _approval_wait_seconds(approval: Approval) -> float:
    created_at = approval.created_at
    if created_at is None:
        return 0.0
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - created_at).total_seconds())


async def _queue_approval(
    db: AsyncSession,
    *,
    run: AgentRun,
    step: AgentStep,
    actor_id: uuid.UUID,
    idempotency_key: str,
) -> Approval:
    # A prior reviewer can drive continuation, but every planned write still
    # belongs to the run's original requester. Keep actor_id for the audit actor.
    requester_id = run.user_id
    raw_arguments: dict[str, Any] | None = None
    if run.execution_mode != "simulated":
        # Approval and reconciliation must hash the same decrypted payload.
        # Failing before any approval state is created keeps this path closed.
        raw_arguments = _open_execution_payload(step.execution_payload)
        if raw_arguments is None:
            raise AgentRunError("approval_payload_expired")
    if run.execution_mode == "simulated":
        approver_id = await _resolve_demo_approver(db, requester_id)
        if approver_id is None:
            raise AgentRunError("demo_approval_reviewer_unavailable")
        self_approval = False
    else:
        approver_id, self_approval = await _resolve_approver(
            db, run.knowledge_base_id, requester_id
        )
    # _resolve_approver 返回 None 表示"发起人非 owner 且无其他 owner"（orphan KB），
    # 此时没有合法复核者，不能回退为发起人自审——否则非 owner 用 write 权限即可
    # 自审自己的写，绕过真复核（REV-002）。approver_id 保持 None，仅在
    # approve_agent_run 的 admin 兜底路径下可决策；self_approval 仅限单 owner KB
    # （requester 本身是 owner）时才为 True。
    approval = Approval(
        agent_run_id=run.id,
        agent_step_id=step.id,
        requester_id=requester_id,
        approver_id=approver_id,
        self_approval=self_approval,
        expires_at=datetime.now(timezone.utc)
        + timedelta(hours=settings.approval_ttl_hours),
        status="pending",
        idempotency_key=idempotency_key,
    )
    step.status = "awaiting_approval"
    db.add(approval)
    run.approvals.append(approval)
    await db.flush()
    if run.execution_mode != "simulated":
        assert raw_arguments is not None
        await create_external_write_operation(
            db,
            run=run,
            step=step,
            approval=approval,
            provider=settings.ticket_provider,
            request_arguments=raw_arguments,
        )
    run.status = "awaiting_approval"
    run.result = _summary(run)
    await _record(
        db,
        actor_id=actor_id,
        action="agent.approval_requested",
        run=run,
        metadata={
            "tool": step.tool_name,
            "step": step.sequence,
            "approver_id": str(approver_id) if approver_id else None,
            "self_approval": self_approval,
        },
    )
    return approval


async def _resolve_approver(
    db: AsyncSession,
    knowledge_base_id: uuid.UUID,
    requester_id: uuid.UUID,
) -> tuple[uuid.UUID | None, bool]:
    """Pick the reviewer for a write approval under real-review governance.

    The approver is the first KB owner other than the requester. When the
    requester is the sole owner (single-owner KB), fall back to the requester and
    flag ``self_approval`` so the run can still proceed while the audit log
    records a self-granted exception. When the requester is not an owner at all
    and no other owner exists, there is no valid reviewer — return None so the
    approval cannot be self-granted (only a platform admin could decide).
    Returns ``(approver_id, self_approval)``.
    """
    owner_ids = list(
        await db.scalars(
            select(Permission.user_id)
            .where(
                Permission.knowledge_base_id == knowledge_base_id,
                Permission.level == "owner",
            )
            # REV-005: 多 owner 时按稳定序选审批人，避免 DB 返回顺序导致
            # 同一 run 每次指派给不同 owner。
            .order_by(Permission.user_id)
        )
    )
    others = [uid for uid in owner_ids if uid != requester_id]
    if others:
        return others[0], False
    if requester_id in owner_ids:
        return requester_id, True
    return None, False


async def _resolve_demo_approver(
    db: AsyncSession,
    requester_id: uuid.UUID,
) -> uuid.UUID | None:
    """Assign simulated Demo writes to an active, non-Demo platform admin."""

    return await db.scalar(
        select(User.id)
        .where(
            User.role == "admin",
            User.is_active.is_(True),
            User.is_demo.is_(False),
            User.id != requester_id,
        )
        .order_by(User.id)
        .limit(1)
    )


async def _continue_run(
    db: AsyncSession,
    *,
    run: AgentRun,
    actor_id: uuid.UUID,
    runtime_settings: dict[str, Any] | None,
    ticket_adapter: TicketAdapter,
    publish_event: EventPublisher | None = None,
    memories: list[dict[str, Any]] | None = None,
    budget_state: dict[str, Any] | None = None,
) -> AgentRun:
    """从第一个未完成步骤继续，遇写工具即稳定地停在审批状态。"""

    for step in sorted(run.steps, key=lambda item: item.sequence):
        if await _run_was_cancelled(db, run):
            await _emit(
                publish_event,
                {"type": "done", "run_id": str(run.id), "status": "cancelled"},
            )
            return run
        if step.status == "completed":
            continue
        if step.status in {"awaiting_approval", "rejected", "failed"}:
            return run
        if is_write_tool(step.tool_name):
            try:
                approval = await _queue_approval(
                    db,
                    run=run,
                    step=step,
                    actor_id=actor_id,
                    idempotency_key=hashlib.sha256(
                        f"{run.id}:{step.sequence}:{step.tool_name}:"
                        f"{json.dumps(step.arguments, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}".encode()
                    ).hexdigest()[:64],
                )
            except AgentRunError as exc:
                error_code = str(exc)
                if error_code not in {
                    "approval_payload_expired",
                    "demo_approval_reviewer_unavailable",
                }:
                    raise
                step.status = "failed"
                step.error = error_code
                run.status = "failed"
                run.error = error_code
                run.result = _summary(run)
                await _record(
                    db,
                    actor_id=actor_id,
                    action=(
                        "agent.approval_payload_expired"
                        if error_code == "approval_payload_expired"
                        else "agent.approval_reviewer_unavailable"
                    ),
                    run=run,
                    metadata={"tool": step.tool_name, "step": step.sequence},
                )
                await db.commit()
                await _emit(
                    publish_event,
                    {
                        "type": "error",
                        "code": run.error,
                        "message": _TOOL_ERROR_MESSAGES[run.error],
                    },
                )
                await _emit(
                    publish_event,
                    {"type": "done", "run_id": str(run.id), "status": run.status},
                )
                return run
            await db.commit()
            await _emit(
                publish_event,
                {
                    "type": "approval_required",
                    "approval": {
                        "id": str(approval.id),
                        "agent_step_id": str(step.id),
                        "tool": step.tool_name,
                    },
                },
            )
            await _emit(
                publish_event,
                {"type": "done", "run_id": str(run.id), "status": run.status},
            )
            return run
        try:
            await _execute_read_step(
                db,
                run=run,
                step=step,
                runtime_settings=runtime_settings,
                ticket_adapter=ticket_adapter,
                publish_event=publish_event,
                memories=memories,
            )
            if await _run_was_cancelled(db, run):
                await _emit(
                    publish_event,
                    {"type": "done", "run_id": str(run.id), "status": "cancelled"},
                )
                return run
        except AgentRunError as exc:
            error_code = str(exc)
            tool_name = step.tool_name
            run, step = await _recover_run_after_read_failure(
                db,
                run=run,
                step=step,
            )
            if run.status not in {"planning", "running"}:
                await db.commit()
                await _emit(
                    publish_event,
                    {"type": "done", "run_id": str(run.id), "status": run.status},
                )
                return run
            _clear_execution_payloads(run)
            step.status = "failed"
            step.error = error_code
            run.status = "failed"
            run.error = error_code
            run.result = _summary(run)
            await _record(
                db,
                actor_id=actor_id,
                action="agent.tool_failed",
                run=run,
                metadata={"tool": tool_name, "reason": run.error},
            )
            await db.commit()
            await _emit(
                publish_event,
                {
                    "type": "error",
                    "code": run.error,
                    "message": _TOOL_ERROR_MESSAGES.get(
                        run.error, "Agent 工具执行失败"
                    ),
                },
            )
            await _emit(
                publish_event,
                {"type": "done", "run_id": str(run.id), "status": run.status},
            )
            return run

        await _record(
            db,
            actor_id=actor_id,
            action="agent.tool_completed",
            run=run,
            metadata={"tool": step.tool_name, "step": step.sequence},
        )
        # 只有已提交的工具结果才可通过 SSE 告知客户端，避免读到暂态结果。
        await db.commit()
        await _emit(
            publish_event,
            {
                "type": "step_completed",
                "step": {
                    "id": str(step.id),
                    "sequence": step.sequence,
                    "tool": step.tool_name,
                    "status": step.status,
                },
            },
        )

    run.status = "completed"
    _clear_execution_payloads(run)
    run.result = _summary(run)
    completed_run_id = run.id
    await _record(db, actor_id=actor_id, action="agent.run_completed", run=run)
    # The task result is the core transaction.  Automatic memory is additive
    # and must never roll a completed run back to running/failed.
    await db.commit()
    if (
        run.workspace_id is not None
        and run.execution_mode != "simulated"
        and not _SKIP_AUTOMATIC_MEMORY.get()
    ):
        try:
            extract_kwargs: dict[str, Any] = {
                "user_id": run.user_id,
                "workspace_id": run.workspace_id,
                "source_message_id": None,
                "source_agent_run_id": completed_run_id,
                # Strictly separate user input from tool/KB/model outputs:
                # never concatenate run.result (which can hold KB snippets or answers).
                "text": run.input,
            }
            if runtime_settings:
                extract_kwargs["runtime_settings"] = runtime_settings
                extract_kwargs["budget_state"] = budget_state
            await extract_memories(db, **extract_kwargs)
            await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.warning(
                "Automatic agent memory extraction failed: %s",
                type(exc).__name__,
            )
    await _emit(
        publish_event,
        {"type": "done", "run_id": str(completed_run_id), "status": "completed"},
    )
    return run


async def start_agent_run(
    db: AsyncSession,
    *,
    knowledge_base_id: uuid.UUID,
    workspace_id: uuid.UUID | None = None,
    existing_run: AgentRun | None = None,
    actor_id: uuid.UUID,
    question: str,
    plan: AgentPlan,
    runtime_settings: dict[str, Any] | None = None,
    ticket_adapter: TicketAdapter | None = None,
    publish_event: EventPublisher | None = None,
    memories: list[dict[str, Any]] | None = None,
    budget_state: dict[str, Any] | None = None,
) -> AgentRun:
    """执行只读步骤，首次写步骤转换为审批而绝不直接产生副作用。"""

    adapter = ticket_adapter or get_ticket_adapter()
    run = existing_run
    if run is None:
        if workspace_id is None and isinstance(db, AsyncSession):
            raise AgentRunError("workspace_required")
        run = await create_agent_run_record(
            db,
            knowledge_base_id=knowledge_base_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            question=question,
        )
    elif (
        run.knowledge_base_id != knowledge_base_id
        or run.workspace_id != workspace_id
        or run.user_id != actor_id
    ):
        raise AgentRunError("agent_run_scope_mismatch")
    run.status = "running"
    await _record(db, actor_id=actor_id, action="agent.run_started", run=run)
    await _emit(
        publish_event,
        {
            "type": "run_started",
            "run_id": str(run.id),
            "trace_id": run.trace_id,
            "status": run.status,
        },
    )

    # 先完整持久化并校验有限计划，避免审批后悄然丢失后续步骤。
    for sequence, planned_step in enumerate(plan.steps, start=1):
        try:
            arguments = validated_arguments(planned_step)
            if is_write_tool(planned_step.tool) and contains_secret_material(arguments):
                raise ToolPolicyError("write arguments contain secret material")
        except ToolPolicyError as exc:
            _clear_execution_payloads(run)
            run.status = "failed"
            run.error = "tool_policy_denied"
            await _record(
                db,
                actor_id=actor_id,
                action="agent.tool_denied",
                run=run,
                metadata={"tool": planned_step.tool, "reason": "invalid_arguments"},
            )
            run.result = _summary(run)
            await db.commit()
            await _emit(
                publish_event,
                {"type": "error", "code": run.error, "message": "Agent 工具策略拒绝"},
            )
            await _emit(
                publish_event,
                {"type": "done", "run_id": str(run.id), "status": run.status},
            )
            raise AgentRunError("tool_policy_denied") from exc

        try:
            execution_payload = _seal_execution_payload(arguments) if is_write_tool(planned_step.tool) else None
        except AgentRunError:
            _clear_execution_payloads(run)
            run.status = "failed"
            run.error = "execution_payload_unavailable"
            await _record(
                db,
                actor_id=actor_id,
                action="agent.execution_payload_unavailable",
                run=run,
                metadata={"tool": planned_step.tool},
            )
            await db.commit()
            await _emit(
                publish_event,
                {"type": "error", "code": run.error, "message": "Agent 执行载荷不可用"},
            )
            await _emit(
                publish_event,
                {"type": "done", "run_id": str(run.id), "status": run.status},
            )
            raise

        step = AgentStep(
            agent_run_id=run.id,
            sequence=sequence,
            tool_name=planned_step.tool,
            status="planned",
            execution_payload=execution_payload,
            arguments=sanitize_tool_data(arguments),
            result={},
        )
        db.add(step)
        run.steps.append(step)
        await db.flush()

    await _emit(
        publish_event,
        {
            "type": "plan",
            "steps": [
                {
                    "id": str(step.id),
                    "sequence": step.sequence,
                    "tool": step.tool_name,
                    "status": step.status,
                    "arguments": step.arguments,
                }
                for step in run.steps
            ],
        },
    )

    # Release the run row before tool I/O so the cancellation endpoint can lock
    # and converge it while a read tool is in flight.
    run.result = _summary(run)
    await db.commit()

    return await _continue_run(
        db,
        run=run,
        actor_id=actor_id,
        runtime_settings=runtime_settings,
        ticket_adapter=adapter,
        publish_event=publish_event,
        memories=memories,
        budget_state=budget_state,
    )


async def _invoke_write_tool(
    db: AsyncSession,
    *,
    run: AgentRun,
    approval: Approval,
    step: AgentStep,
    actor_id: uuid.UUID,
    adapter: TicketAdapter,
    execution_arguments: dict[str, Any],
    operation: Any,
    runtime_settings: dict[str, Any] | None,
) -> dict[str, Any]:
    """finding-12 extraction: invoke the approved write tool with timeout,
    failure bookkeeping, and outcome metrics. Returns the ticket payload on
    success; raises AgentRunError on failure after freezing state.
    """
    write_started = time.perf_counter()
    write_outcome = "completed"
    try:
        if step.tool_name == "create_ticket":
            ticket = await asyncio.wait_for(
                adapter.create_ticket(
                    db=db,
                    knowledge_base_id=run.knowledge_base_id,
                    # The adapter persists the ticket requester.  ``actor_id``
                    # is the reviewer who executed the approval and remains in
                    # Approval.decided_by and the audit log; it must never
                    # replace the original requester on the external record.
                    requester_id=approval.requester_id,
                    summary=str(execution_arguments["summary"]),
                    description=str(execution_arguments["description"]),
                    priority=str(execution_arguments["priority"]),
                    idempotency_key=approval.idempotency_key,
                ),
                timeout=float((runtime_settings or {}).get("agent_tool_timeout_seconds", 10)),
            )
        elif step.tool_name == "update_ticket":
            ticket = await asyncio.wait_for(
                adapter.update_ticket(
                    db=db,
                    knowledge_base_id=run.knowledge_base_id,
                    ticket_key=str(execution_arguments["ticket_key"]),
                    status=execution_arguments.get("status"),
                    comment=execution_arguments.get("comment"),
                    idempotency_key=approval.idempotency_key,
                ),
                timeout=float((runtime_settings or {}).get("agent_tool_timeout_seconds", 10)),
            )
        else:
            # This state can only be reached after the approval has been
            # claimed. Treat it as an invariant violation and never invoke an
            # adapter for an unknown operation.
            observe_approval_safety_violation()
            raise AgentRunError("approval_requires_write_tool")
    except AgentRunError:
        write_outcome = "failed"
        approval.status = "failed"
        step.status = "failed"
        step.error = "write_operation_invalid"
        run.status = "failed"
        run.error = "write_operation_invalid"
        run.result = _summary(run, write_outcome="indeterminate")
        await _record(
            db,
            actor_id=actor_id,
            action="agent.approval_failed",
            run=run,
            metadata={"approval_id": str(approval.id), "reason": "write_operation_invalid"},
        )
        mark_indeterminate(operation, note="write_operation_invalid")
        if run.source_conversation_id is not None:
            await update_task_message(db, run=run)
        await db.commit()
        raise
    except Exception as exc:
        # 外部系统可能已接收请求却在响应阶段失败；冻结该审批，避免重试造成重复写入。
        error_code = "tool_timeout" if isinstance(exc, TimeoutError) else "tool_failed"
        write_outcome = "timeout" if error_code == "tool_timeout" else "failed"
        approval.status = "failed"
        step.status = "failed"
        step.error = error_code
        run.status = "failed"
        run.error = error_code
        run.result = _summary(run, write_outcome="indeterminate")
        await _record(
            db,
            actor_id=actor_id,
            action="agent.tool_failed",
            run=run,
            metadata={"tool": step.tool_name, "reason": error_code},
        )
        await _record(
            db,
            actor_id=actor_id,
            action="agent.approval_failed",
            run=run,
            metadata={"approval_id": str(approval.id), "reason": error_code},
        )
        # Keep the encrypted payload for a later query-only reconciliation. A
        # timeout may have reached Jira even though no response was received.
        mark_indeterminate(operation, note=error_code)
        if run.source_conversation_id is not None:
            await update_task_message(db, run=run)
        await db.commit()
        raise AgentRunError(error_code) from exc
    finally:
        observe_tool(
            tool=step.tool_name,
            mode="write",
            outcome=write_outcome,
            duration_seconds=time.perf_counter() - write_started,
        )
    return ticket


async def _reject_approval(
    db: AsyncSession,
    *,
    run: AgentRun,
    approval: Approval,
    step: AgentStep,
    actor_id: uuid.UUID,
) -> AgentRun:
    """finding-12 extraction: rejected branch of approve_agent_run."""
    _clear_execution_payloads(run)
    approval.status = "rejected"
    step.status = "rejected"
    operation = await operation_for_approval(db, approval.id)
    if operation is not None and operation.status == "prepared":
        operation.status = "reconciled"
        operation.reconciliation_note = "approval_rejected_no_external_write"
        operation.reconciled_at = datetime.now(timezone.utc)
    run.status = "denied"
    run.result = _summary(run)
    await _record(db, actor_id=actor_id, action="agent.approval_rejected", run=run)
    await db.commit()
    observe_approval_wait(outcome="rejected", duration_seconds=_approval_wait_seconds(approval))
    return run


async def _reconcile_prepared_operation(
    db: AsyncSession, approval_id: uuid.UUID, *, note: str
) -> None:
    """REV-004: 终态审批（过期/取消/预算失败）清理仍处 ``prepared`` 的外部写 operation。

    ``_queue_approval`` 在批准前就以 ``prepared`` 创建外部写 operation，
    它不可被 ``reconcile_external_write`` 对账（只接受 inflight/indeterminate），
    且会被知识库删除的 ``unreconciled_external_writes`` 计数卡住。reject 路径
    已在 ``_reject_approval`` reconcile；其余终态路径必须同样处理，否则每个
    过期/取消/预算失败的审批都会永久 pin 住其知识库使其不可删除。
    """
    operation = await operation_for_approval(db, approval_id)
    if operation is not None and operation.status == "prepared":
        operation.status = "reconciled"
        operation.reconciliation_note = note
        operation.reconciled_at = datetime.now(timezone.utc)


async def _complete_simulated_approval(
    db: AsyncSession,
    *,
    run: AgentRun,
    approval: Approval,
    step: AgentStep,
    actor_id: uuid.UUID,
) -> AgentRun:
    """finding-12 extraction: simulated approval short-circuit.

    Demo approvals exercise the same state machine without creating an
    external-write ledger, local ServiceTicket, or Jira request.
    """
    simulated_ticket = f"SIM-{str(run.id).replace('-', '')[:8].upper()}"
    approval.status = "approved"
    step.status = "completed"
    step.result = {
        "simulated": True,
        "ticket_key": simulated_ticket,
        "message": "模拟操作已完成。",
    }
    _clear_execution_payloads(run)
    run.status = "completed"
    run.error = None
    run.result = {
        **_summary(run),
        "simulated": True,
        "ticket_key": simulated_ticket,
    }
    await _record(
        db,
        actor_id=actor_id,
        action="agent.simulated_approval_completed",
        run=run,
        metadata={"tool": step.tool_name, "ticket_key": simulated_ticket},
    )
    await _record(
        db,
        actor_id=actor_id,
        action="agent.approval_approved",
        run=run,
        metadata={"approval_id": str(approval.id), "simulated": True},
    )
    await db.commit()
    observe_approval_wait(outcome="approved", duration_seconds=_approval_wait_seconds(approval))
    return run


async def approve_agent_run(
    db: AsyncSession,
    *,
    run_id: uuid.UUID,
    approval_id: uuid.UUID,
    actor_id: uuid.UUID,
    decision: str,
    runtime_settings: dict[str, Any] | None = None,
    ticket_adapter: TicketAdapter | None = None,
    actor_is_admin: bool = False,
    budget_state: dict[str, Any] | None = None,
) -> AgentRun:
    """决策只允许一次；已批准的审批始终返回原 Run，不重复执行写工具。"""

    # Keep the same Run -> Approval lock order used by cancellation and failure
    # cleanup.  The Run lock is necessary because the requester may otherwise
    # cancel an ``awaiting_approval`` aggregate while this approval is already
    # executing an external adapter call.
    run = await db.scalar(
        select(AgentRun)
        .options(selectinload(AgentRun.steps), selectinload(AgentRun.approvals))
        .where(AgentRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    # The Approval lock makes “check pending -> mark executing” atomic with
    # respect to other approval decisions after the Run lock is held.
    approval = await db.scalar(
        select(Approval)
        .where(Approval.id == approval_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None or approval is None or approval.agent_run_id != run_id:
        raise AgentRunError("approval_not_found")
    # 幂等：已批准的审批始终返回原 Run，不重复执行写工具。
    if approval.status == "approved":
        return run
    if approval.status != "pending":
        raise AgentRunError("approval_already_decided")
    _require_approval_actor(
        approval,
        actor_id=actor_id,
        actor_is_admin=actor_is_admin,
    )
    # TTL：仅对仍未决策的 pending 审批检查过期；approved 不被误判。
    now = datetime.now(timezone.utc)
    expires_at = approval.expires_at
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= now:
            approval.status = "expired"
            step = await db.get(AgentStep, approval.agent_step_id)
            if step is not None:
                step.status = "cancelled"
            run.status = "cancelled"
            run.error = "approval_expired"
            run.result = _summary(run)
            await _reconcile_prepared_operation(
                db, approval.id, note="approval_expired_no_external_write"
            )
            await _record(
                db,
                actor_id=actor_id,
                action="agent.approval_expired",
                run=run,
                metadata={"tool": step.tool_name if step is not None else None},
            )
            await db.commit()
            raise AgentRunError("approval_expired")
    step = await db.get(AgentStep, approval.agent_step_id)
    if step is None:
        raise AgentRunError("approval_step_not_found")

    approval.decided_by = actor_id
    approval.decided_at = datetime.now(timezone.utc)
    if decision == "rejected":
        return await _reject_approval(db, run=run, approval=approval, step=step, actor_id=actor_id)
    if decision != "approved":
        raise AgentRunError("invalid_approval_decision")

    if run.execution_mode == "simulated":
        return await _complete_simulated_approval(
            db, run=run, approval=approval, step=step, actor_id=actor_id
        )

    # 先持久化执行租约，再调用外部 Adapter；后续并发请求只能看到 executing/failed。
    operation = await operation_for_approval(db, approval.id)
    if operation is None:
        # Old rows created before the ledger migration are upgraded lazily on
        # their first approval without changing their original authorization.
        operation = await create_external_write_operation(
            db,
            run=run,
            step=step,
            approval=approval,
            provider=settings.ticket_provider,
        )
    approval.status = "executing"
    mark_inflight(operation)
    await db.commit()
    adapter = ticket_adapter or get_ticket_adapter()
    # 对外展示的 arguments 是脱敏快照；原始写载荷以环境密钥加密并可跨进程读取。
    execution_arguments = _open_execution_payload(step.execution_payload)
    if execution_arguments is None:
        approval.status = "failed"
        step.status = "failed"
        step.error = "approval_payload_expired"
        run.status = "failed"
        run.error = "approval_payload_expired"
        run.result = _summary(run)
        await _record(
            db,
            actor_id=actor_id,
            action="agent.approval_payload_expired",
            run=run,
            metadata={"tool": step.tool_name},
        )
        await _record(
            db,
            actor_id=actor_id,
            action="agent.approval_failed",
            run=run,
            metadata={"approval_id": str(approval.id), "reason": "approval_payload_expired"},
        )
        _clear_execution_payloads(run)
        mark_indeterminate(operation, note="approval_payload_expired")
        run.result = _summary(run, write_outcome="indeterminate")
        if run.source_conversation_id is not None:
            await update_task_message(db, run=run)
        await db.commit()
        raise AgentRunError("approval_payload_expired")
    write_started = time.perf_counter()
    ticket = await _invoke_write_tool(
        db,
        run=run,
        approval=approval,
        step=step,
        actor_id=actor_id,
        adapter=adapter,
        execution_arguments=execution_arguments,
        operation=operation,
        runtime_settings=runtime_settings,
    )
    write_duration_ms = max(0, int((time.perf_counter() - write_started) * 1000))

    step.execution_payload = None
    approval.status = "approved"
    step.status = "completed"
    step.result = {
        **sanitize_tool_data({"ticket": ticket}),
        "_timing": {"duration_ms": write_duration_ms},
    }
    safe_ticket = sanitize_tool_data(ticket)
    mark_succeeded(
        operation,
        result=safe_ticket if isinstance(safe_ticket, dict) else {"ticket": safe_ticket},
        external_id=str(ticket.get("key") or "") if isinstance(ticket, dict) else None,
    )
    run.status = "running"
    run.result = _summary(run, write_outcome="succeeded")
    await _record(
        db,
        actor_id=actor_id,
        action="agent.approval_approved",
        run=run,
        metadata={"approval_id": str(approval.id), "tool": step.tool_name},
    )
    await _record(
        db,
        actor_id=actor_id,
        action="agent.write_completed",
        run=run,
        metadata={"tool": step.tool_name, "external_id": operation.external_id},
    )
    # The external write has already succeeded.  Make its approval/result
    # durable before any following read tool can time out and require rollback.
    await db.commit()
    observe_approval_wait(outcome="approved", duration_seconds=_approval_wait_seconds(approval))
    memories = None
    if run.workspace_id is not None and any(
        step.tool_name == "search_knowledge" and step.status == "planned" for step in run.steps
    ):
        try:
            memories = await active_memory_context(
                db, user_id=run.user_id, workspace_id=run.workspace_id, question=run.input,
                runtime_settings=runtime_settings, budget_state=budget_state,
            )
        except Exception as exc:
            await db.rollback()
            await db.refresh(run)
            logger.warning("Agent memory context load failed after approval: %s", type(exc).__name__)
    return await _continue_run(
        db,
        run=run,
        actor_id=actor_id,
        runtime_settings=runtime_settings,
        ticket_adapter=adapter,
        budget_state=budget_state,
        memories=memories,
    )
