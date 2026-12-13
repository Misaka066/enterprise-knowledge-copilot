"""受控 IT 服务台 Agent Run 的创建、查询和人工审批接口。"""
import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db import get_db
from app.deps import AuthContext, accessible_kb_ids, get_auth_context, require_kb_permission
from app.models.agent import AgentRun, AgentStep, Approval
from app.models.knowledge_base import KnowledgeBase
from app.models.model_cost import ModelCostEntry
from app.models.user import User
from app.models.workspace import Workspace
from app.observability.budget import ModelBudgetExceededError
from app.schemas.agent import AgentRunOut, AgentRunRequest, AgentRunSummaryOut, ApprovalDecision
from app.services.agent_run_service import (
    AgentRunEvent,
    AgentRunPlanningCancelled,
    AgentRunPreparationError,
    AgentRunError,
    AgentRunWritePermissionRequired,
    attach_task_messages,
    default_agent_run_coordinator,
    sync_task_message,
)
from app.services import chat_service

from app.services.public_diagnostics import public_payload

router = APIRouter()


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def _encode_sse(events: AsyncIterator[AgentRunEvent], *, include_admin_metrics: bool = False) -> AsyncIterator[str]:
    try:
        async for event in events:
            yield _sse(event if include_admin_metrics else public_payload(event))
    finally:
        await events.aclose()


def _out(run: AgentRun) -> AgentRunOut:
    out = AgentRunOut.model_validate(run).model_copy(
        update={"simulated": run.execution_mode == "simulated"}
    )
    enriched_steps = []
    for step in out.steps:
        dur = step.duration_ms
        if dur is None and isinstance(step.result, dict):
            timing = step.result.get("_timing")
            if isinstance(timing, dict) and isinstance(timing.get("duration_ms"), (int, float)):
                dur = max(0, int(timing["duration_ms"]))
        enriched_steps.append(step.model_copy(update={"duration_ms": dur}))
    total_dur = out.total_duration_ms
    if total_dur is None:
        timing = out.result.get("_timing") if isinstance(out.result, dict) else None
        if isinstance(timing, dict) and isinstance(timing.get("total_duration_ms"), (int, float)):
            total_dur = max(0, int(timing["total_duration_ms"]))
        elif out.created_at and out.updated_at and out.status in {"completed", "failed", "denied", "cancelled"}:
            delta_ms = int((out.updated_at - out.created_at).total_seconds() * 1000)
            if delta_ms >= 0:
                total_dur = delta_ms
    return out.model_copy(update={"total_duration_ms": total_dur, "steps": enriched_steps})


def _strip_run_timing(out: AgentRunOut) -> AgentRunOut:
    if not isinstance(out, AgentRunOut):
        return out
    return out.model_copy(update={
        "total_duration_ms": None,
        "result": public_payload(out.result or {}),
        "model_cost": 0.0,
        "steps": [step.model_copy(update={
            "duration_ms": None, "result": public_payload(step.result or {}),
        }) for step in out.steps],
    })


def _out_for_context(run: AgentRun, context: AuthContext) -> AgentRunOut:
    out = _out(run)
    if context.user.role == "admin" and not context.is_demo:
        return out
    return _strip_run_timing(out)


def _redacted_demo_approval_out(run: AgentRun) -> AgentRunOut:
    """Return an approval outcome without Demo conversation content."""

    payload = _out(run).model_dump()
    ticket_key = str((run.result or {}).get("ticket_key") or "").strip()
    payload.update(
        {
            "source_conversation_id": None,
            "input": "Demo 模拟写操作",
            "trace_id": "redacted",
            "result": {
                "simulated": True,
                **({"ticket_key": ticket_key} if ticket_key.startswith("SIM-") else {}),
            },
            "steps": [
                {
                    "id": step.id,
                    "sequence": step.sequence,
                    "tool_name": step.tool_name,
                    "status": step.status,
                    "arguments": {},
                    "result": {},
                    "error": step.error,
                }
                for step in run.steps
            ],
            "approvals": [],
        }
    )
    return AgentRunOut.model_validate(payload)


def _outside_evaluation():
    return ~exists().where(Workspace.id == AgentRun.workspace_id, Workspace.workspace_type == "evaluation")


async def _load_run(db: AsyncSession, run_id: uuid.UUID) -> AgentRun | None:
    return await db.scalar(
        select(AgentRun)
        .options(selectinload(AgentRun.steps), selectinload(AgentRun.approvals))
        .where(AgentRun.id == run_id, _outside_evaluation())
        .execution_options(populate_existing=True)
    )


async def _attach_model_cost(db: AsyncSession, run: AgentRun) -> AgentRun:
    run.__dict__["model_cost"] = float(
        (await db.scalar(
            select(func.coalesce(func.sum(ModelCostEntry.actual_cost), 0)).where(
                ModelCostEntry.agent_run_id == run.id, ModelCostEntry.status.in_(("settled", "charged"))
            )
        )) or 0
    )
    return run


async def _require_run_access(
    run: AgentRun,
    user: User,
    db: AsyncSession,
    *,
    demo_session_id: str | None = None,
    approval_id: uuid.UUID | None = None,
    allow_pending_approval_actor_without_kb_access: bool = False,
) -> None:
    approvals = getattr(run, "approvals", None) or []
    target_approval = next(
        (approval for approval in approvals if approval.id == approval_id), None
    ) if approval_id is not None else None
    expiry = run.expires_at
    if expiry is not None and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    is_demo_admin_approval = bool(
        run.demo_session_id is not None
        and getattr(run, "execution_mode", "normal") == "simulated"
        and user.role == "admin"
        and not getattr(user, "is_demo", False)
        and target_approval is not None
        and target_approval.status == "pending"
        and target_approval.approver_id == user.id
        and expiry is not None
        and expiry > datetime.now(timezone.utc)
    )
    if run.demo_session_id is not None and not is_demo_admin_approval:
        if (
            run.user_id != user.id
            or not demo_session_id
            or run.demo_session_id != demo_session_id
            or expiry is None
            or expiry <= datetime.now(timezone.utc)
        ):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent run not found")
    elif getattr(user, "is_demo", False):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent run not found")
    # 真复核：admin、发起人、或该审批的指派复核者（approver）可放行。
    # approver 是 KB owner 而非 run 发起人，故不能只按 run.user_id 放行。
    # 指定 approval_id 时精确匹配该审批；未指定时（如审批人从待审批队列打开
    # run 详情）只要该用户是 run 下任一 pending 审批的指派复核者即可放行——
    # 仅授予"被指派复核该具体 run"的读权限，不扩大暴露。
    if approval_id is not None:
        is_approver = any(
            approval.id == approval_id
            and approval.status == "pending"
            and approval.approver_id == user.id
            for approval in approvals
        )
    else:
        is_approver = any(
            approval.approver_id == user.id and approval.status == "pending"
            for approval in approvals
        )

    # An approval actor whose KB access was fully revoked still needs to reach
    # the coordinator once for an approved decision: the second, write-level
    # check must mark the approval/run/operation failed and clear the payload.
    # This narrow exception never grants run reads or rejection access; it only
    # applies to a currently pending approval owned by this actor/admin.
    if getattr(user, "is_demo", False):
        await require_kb_permission(run.knowledge_base_id, user, db, levels=("read",))
    else:
        try:
            await require_kb_permission(run.knowledge_base_id, user, db)
        except HTTPException:
            can_reach_write_cleanup = (
                allow_pending_approval_actor_without_kb_access
                and target_approval is not None
                and target_approval.status == "pending"
                and (
                    user.role == "admin"
                    or target_approval.approver_id == user.id
                )
            )
            if not can_reach_write_cleanup:
                raise
    if user.role != "admin" and run.user_id != user.id and not is_approver:
        # 避免通过存在性差异枚举其他用户的任务记录。
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent run not found")


@router.get("/agent-runs", response_model=list[AgentRunSummaryOut])
async def list_agent_runs(
    knowledge_base_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    status_filter: str | None = Query(default=None, alias="status"),
    pending_approval_for: bool = Query(default=False, alias="pending_approval_for"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> list[AgentRunSummaryOut]:
    user = context.user
    allowed = await accessible_kb_ids(user, db)
    pending_approval = exists(
        select(Approval.id).where(
            Approval.agent_run_id == AgentRun.id,
            Approval.status == "pending",
        )
    )
    pending_approval_id = (
        select(Approval.id)
        .where(
            Approval.agent_run_id == AgentRun.id,
            Approval.status == "pending",
        )
        .order_by(Approval.created_at)
        .limit(1)
        .correlate(AgentRun)
        .scalar_subquery()
    )
    pending_approval_tool = (
        select(AgentStep.tool_name)
        .join(Approval, Approval.agent_step_id == AgentStep.id)
        .where(
            Approval.agent_run_id == AgentRun.id,
            Approval.status == "pending",
        )
        .order_by(Approval.created_at)
        .limit(1)
        .correlate(AgentRun)
        .scalar_subquery()
    )
    pending_approval_expires_at = (
        select(Approval.expires_at)
        .where(
            Approval.agent_run_id == AgentRun.id,
            Approval.status == "pending",
        )
        .order_by(Approval.created_at)
        .limit(1)
        .correlate(AgentRun)
        .scalar_subquery()
    )
    model_cost = (
        select(func.coalesce(func.sum(ModelCostEntry.actual_cost), 0))
        .where(ModelCostEntry.agent_run_id == AgentRun.id, ModelCostEntry.status.in_(("settled", "charged")))
        .correlate(AgentRun)
        .scalar_subquery()
    )
    stmt = select(
        AgentRun,
        pending_approval.label("pending_approval"),
        pending_approval_id.label("pending_approval_id"),
        pending_approval_tool.label("pending_approval_tool"),
        pending_approval_expires_at.label("pending_approval_expires_at"),
        model_cost.label("model_cost"),
    ).where(_outside_evaluation())
    if pending_approval_for:
        # finding-01 待审批队列：复核者查看指派给自己的待审批任务。admin 作为
        # 治理兜底可复核任意审批，故队列展示全部 pending 审批；非 admin 只看到
        # 指派给自己的（approver_id == user.id），不暴露他人普通任务列表。
        if user.role == "admin":
            stmt = stmt.where(
                or_(
                    AgentRun.demo_session_id.is_(None),
                    exists(
                        select(Approval.id).where(
                            Approval.agent_run_id == AgentRun.id,
                            Approval.approver_id == user.id,
                            Approval.status == "pending",
                        )
                    )
                ),
                pending_approval,
            )
        else:
            stmt = stmt.where(
                exists(
                    select(Approval.id).where(
                        Approval.agent_run_id == AgentRun.id,
                        Approval.approver_id == user.id,
                        Approval.status == "pending",
                    )
                )
            )
    else:
        stmt = stmt.where(AgentRun.user_id == user.id)
    if context.is_demo:
        stmt = stmt.where(
            AgentRun.demo_session_id == context.demo_session_id,
            AgentRun.expires_at > datetime.now(timezone.utc),
        )
    elif not (pending_approval_for and user.role == "admin"):
        stmt = stmt.where(AgentRun.demo_session_id.is_(None))
    else:
        stmt = stmt.where(
            or_(
                AgentRun.demo_session_id.is_(None),
                AgentRun.expires_at > datetime.now(timezone.utc),
            )
        )
    if allowed is not None:
        stmt = stmt.where(AgentRun.knowledge_base_id.in_(allowed))
    if knowledge_base_id is not None:
        stmt = stmt.where(AgentRun.knowledge_base_id == knowledge_base_id)
    if workspace_id is not None:
        stmt = stmt.where(AgentRun.workspace_id == workspace_id)
    if q and q.strip() and not (pending_approval_for and user.role == "admin"):
        # finding-19: cap ilike input for the same reason as /knowledge-bases.
        stmt = stmt.where(AgentRun.input.ilike(f"%{q.strip()[:200]}%"))
    if status_filter:
        stmt = stmt.where(AgentRun.status == status_filter)
    stmt = stmt.order_by(AgentRun.updated_at.desc()).offset(offset).limit(limit)
    rows = (await db.execute(stmt)).all()
    return [
        AgentRunSummaryOut(
            id=run.id,
            knowledge_base_id=run.knowledge_base_id,
            workspace_id=run.workspace_id,
            source_conversation_id=(
                None
                if pending_approval_for and user.role == "admin" and run.demo_session_id is not None
                else run.source_conversation_id
            ),
            execution_mode=run.execution_mode or "normal",
            simulated=(run.execution_mode == "simulated"),
            routing_mode=run.routing_mode or "explicit",
            routing_reason=run.routing_reason or "legacy_explicit_task",
            input=(
                "Demo 模拟写操作"
                if pending_approval_for and user.role == "admin" and run.demo_session_id is not None
                else run.input
            ),
            status=run.status,
            trace_id=(
                "redacted"
                if pending_approval_for and user.role == "admin" and run.demo_session_id is not None
                else run.trace_id
            ),
            result=(
                {}
                if pending_approval_for and user.role == "admin" and run.demo_session_id is not None
                else run.result if user.role == "admin" and not context.is_demo else public_payload(run.result)
            ),
            error=(
                None
                if pending_approval_for and user.role == "admin" and run.demo_session_id is not None
                else run.error
            ),
            pending_approval=bool(has_pending_approval),
            pending_approval_id=approval_id,
            pending_approval_tool=approval_tool,
            pending_approval_expires_at=approval_expires_at,
            model_cost=float(cost or 0) if user.role == "admin" and not context.is_demo else 0.0,
            created_at=run.created_at,
            updated_at=run.updated_at,
        )
        for run, has_pending_approval, approval_id, approval_tool, approval_expires_at, cost in rows
    ]


@router.post("/knowledge-bases/{kb_id}/agent-runs")
async def create_agent_run(
    kb_id: uuid.UUID,
    payload: AgentRunRequest,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    user = context.user
    await require_kb_permission(kb_id, user, db)
    kb = await db.get(KnowledgeBase, kb_id)
    if kb is None or kb.workspace_id is None:
        raise HTTPException(status_code=404, detail="Knowledge base workspace not found")
    # End the permission read before budget preflight opens an owned session.
    # Closing also detaches user/kb from later planning rollback paths.
    if isinstance(db, AsyncSession):
        await db.close()

    async def create_source_conversation() -> uuid.UUID:
        conversation = await chat_service.get_or_create_conversation(
            db,
            workspace_id=kb.workspace_id,
            kb_ids=[kb_id],
            user=user,
            conversation_id=None,
            question=payload.question,
            demo_session_id=context.demo_session_id,
            expires_at=context.expires_at if context.is_demo else None,
        )
        return conversation.id

    coordinator = default_agent_run_coordinator()

    async def ensure_write_access() -> None:
        if context.is_demo:
            return
        try:
            await require_kb_permission(
                kb_id,
                user,
                db,
                levels=("write", "owner"),
            )
        except HTTPException as exc:
            raise AgentRunWritePermissionRequired(exc.detail) from exc

    try:
        handle = await coordinator.prepare_start(
            db,
            knowledge_base_id=kb_id,
            workspace_id=kb.workspace_id,
            actor_id=user.id,
            question=payload.question,
            ensure_write_access=ensure_write_access,
            create_source_conversation=create_source_conversation,
            demo_session_id=context.demo_session_id,
            expires_at=context.expires_at if context.is_demo else None,
            execution_mode="simulated" if context.is_demo else "normal",
        )
    except AgentRunPlanningCancelled:
        raise
    except AgentRunPreparationError as exc:
        raise HTTPException(status_code=429, detail=exc.code) from exc
    except ModelBudgetExceededError as exc:
        raise HTTPException(status_code=429, detail=getattr(exc, "code", "model_budget_exhausted")) from exc
    except AgentRunWritePermissionRequired as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=exc.detail,
        ) from exc

    if handle.run is not None and handle.run.source_conversation_id is not None:
        await attach_task_messages(
            db, run=handle.run, conversation_id=handle.run.source_conversation_id
        )

    return StreamingResponse(
        _encode_sse(coordinator.stream(handle), include_admin_metrics=user.role == "admin" and not context.is_demo),
        media_type="text/event-stream",
    )


@router.get("/agent-runs/{run_id}", response_model=AgentRunOut)
async def get_agent_run(
    run_id: uuid.UUID,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> AgentRunOut:
    user = context.user
    run = await _load_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent run not found")
    await _require_run_access(run, user, db, demo_session_id=context.demo_session_id)
    return _out_for_context(await _attach_model_cost(db, run), context)


@router.post("/agent-runs/{run_id}/cancel", response_model=AgentRunOut)
async def cancel_agent_run_endpoint(
    run_id: uuid.UUID,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> AgentRunOut:
    user = context.user
    run = await _load_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent run not found")
    await _require_run_access(run, user, db, demo_session_id=context.demo_session_id)
    try:
        await default_agent_run_coordinator().cancel(
            db, run_id=run_id, actor_id=user.id, reason="user_requested"
        )
    except AgentRunError as exc:
        code = str(exc)
        if code == "agent_run_not_found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Agent run not found"
            ) from exc
        if code in {"approval_decision_required", "agent_run_not_cancellable"}:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=code) from exc
        raise
    refreshed = await _load_run(db, run_id)
    if refreshed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent run not found")
    await sync_task_message(db, run=refreshed)
    return _out_for_context(await _attach_model_cost(db, refreshed), context)


@router.post("/agent-runs/{run_id}/approvals/{approval_id}", response_model=AgentRunOut)
async def decide_approval(
    run_id: uuid.UUID,
    approval_id: uuid.UUID,
    payload: ApprovalDecision,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> AgentRunOut:
    user = context.user
    run = await _load_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent run not found")
    is_demo_admin_approval = bool(
        run.demo_session_id is not None
        and run.execution_mode == "simulated"
        and user.role == "admin"
        and not context.is_demo
    )
    await _require_run_access(
        run,
        user,
        db,
        demo_session_id=context.demo_session_id,
        approval_id=approval_id,
        allow_pending_approval_actor_without_kb_access=payload.decision == "approved",
    )

    async def ensure_write_access() -> None:
        try:
            await require_kb_permission(
                run.knowledge_base_id, user, db, levels=("write", "owner")
            )
        except HTTPException as exc:
            raise AgentRunWritePermissionRequired(
                "Agent write permission required"
            ) from exc

    try:
        await default_agent_run_coordinator().approve(
            db,
            run=run,
            approval_id=approval_id,
            actor_id=user.id,
            decision=payload.decision,
            ensure_write_access=ensure_write_access,
            actor_is_admin=user.role == "admin",
        )
        # approve_agent_run commits server-generated timestamps. Reload the
        # aggregate before FastAPI/Pydantic serializes it; otherwise an expired
        # updated_at attribute attempts async IO outside greenlet context.
        refreshed = await _load_run(db, run_id)
        if refreshed is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent run not found")
        await sync_task_message(db, run=refreshed)
        refreshed = await _attach_model_cost(db, refreshed)
        return (
            _redacted_demo_approval_out(refreshed)
            if is_demo_admin_approval
            else _out_for_context(refreshed, context)
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Approval forbidden") from exc
    except AgentRunWritePermissionRequired as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=exc.detail,
        ) from exc
    except AgentRunError as exc:
        code = str(exc)
        if code in {"approval_already_decided", "approval_payload_expired"}:
            response_status = status.HTTP_409_CONFLICT
        elif code in {"tool_failed", "tool_timeout"}:
            response_status = status.HTTP_502_BAD_GATEWAY
        else:
            response_status = status.HTTP_404_NOT_FOUND
        detail = "Approval not found" if code == "approval_not_found" else code
        raise HTTPException(status_code=response_status, detail=detail) from exc
