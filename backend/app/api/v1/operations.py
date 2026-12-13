"""Restricted runtime-health and external-write reconciliation endpoints."""

import uuid

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_db
from app.deps import require_admin
from app.models.agent import AgentRun, AgentStep, Approval, ExternalWriteOperation
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.agent import ExternalWriteOperationOut, ExternalWriteReconcileOut
from app.services.agent_run_service import open_execution_payload_for_reconciliation
from app.services.audit_service import record_audit_log
from app.services.external_write_service import (
    ExternalWriteReconciliationError,
    reconcile_external_write,
)
from app.services.ticket_service import get_ticket_adapter
from app.services.observability_service import (
    TrafficScope,
    get_observability_summary,
    get_observability_trace_detail,
    list_observability_traces,
)
from app.providers.resilience import provider_runtime_health


router = APIRouter(prefix="/admin")


@router.get("/runtime-health")
async def runtime_health(user: User = Depends(require_admin)) -> dict:
    """No provider credentials, prompts, or raw responses are returned here."""
    runtime = await provider_runtime_health()
    return {
        "status": "ok",
        "release": settings.git_sha,
        "provider_resilience": {
            "retry_attempts": settings.provider_retry_attempts,
            "circuit_failure_threshold": settings.provider_circuit_failure_threshold,
            "circuit_window_seconds": settings.provider_circuit_window_seconds,
            "circuit_open_seconds": settings.provider_circuit_open_seconds,
            "metadata_health_interval_seconds": settings.provider_metadata_health_interval_seconds,
            **runtime,
        },
    }


def _visible_operations():
    return (select(ExternalWriteOperation)
            .join(AgentRun, AgentRun.id == ExternalWriteOperation.agent_run_id)
            .join(Workspace, Workspace.id == AgentRun.workspace_id)
            .where(Workspace.workspace_type != "evaluation"))


@router.get("/external-write-operations", response_model=list[ExternalWriteOperationOut])
async def list_external_write_operations(
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[ExternalWriteOperation]:
    statement = _visible_operations().order_by(ExternalWriteOperation.updated_at.desc())
    if status_filter:
        statement = statement.where(ExternalWriteOperation.status == status_filter)
    return list((await db.scalars(statement.limit(limit))).all())


@router.get("/external-write-operations/{operation_id}", response_model=ExternalWriteOperationOut)
async def get_external_write_operation(
    operation_id: uuid.UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> ExternalWriteOperation:
    operation = await db.scalar(_visible_operations().where(ExternalWriteOperation.id == operation_id))
    if operation is None:
        raise HTTPException(status_code=404, detail="External write operation not found")
    return operation


@router.post(
    "/external-write-operations/{operation_id}/reconcile",
    response_model=ExternalWriteReconcileOut,
)
async def reconcile_external_write_operation(
    operation_id: uuid.UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> ExternalWriteReconcileOut:
    # Match the approval path’s lock order and keep fixtures off the live adapter.
    run = await db.scalar(
        select(AgentRun).join(ExternalWriteOperation, ExternalWriteOperation.agent_run_id == AgentRun.id)
        .join(Workspace, Workspace.id == AgentRun.workspace_id)
        .where(ExternalWriteOperation.id == operation_id, Workspace.workspace_type != "evaluation")
        .with_for_update(of=AgentRun)
    )
    if run is None:
        raise HTTPException(status_code=404, detail="External write operation not found")
    operation = await db.scalar(
        select(ExternalWriteOperation).where(ExternalWriteOperation.id == operation_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if operation is None:
        raise HTTPException(status_code=404, detail="External write operation not found")
    step = await db.get(AgentStep, operation.agent_step_id)
    approval = await db.get(Approval, operation.approval_id)
    if step is None or approval is None:
        raise HTTPException(status_code=409, detail="External write operation is incomplete")
    arguments = open_execution_payload_for_reconciliation(step.execution_payload)
    if arguments is None:
        raise HTTPException(status_code=409, detail="approval_payload_expired")
    try:
        result, replacement = await reconcile_external_write(
            db,
            operation=operation,
            run=run,
            step=step,
            approval=approval,
            execution_arguments=arguments,
            adapter=get_ticket_adapter(),
        )
    except ExternalWriteReconciliationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await record_audit_log(
        db,
        actor_id=user.id,
        action="external_write.reconciled",
        resource_type="external_write_operation",
        resource_id=operation.id,
        metadata={"state": result.state, "operation": operation.operation},
        commit=False,
    )
    await db.commit()
    await db.refresh(operation)
    return ExternalWriteReconcileOut(
        operation=ExternalWriteOperationOut.model_validate(operation),
        reconciliation_state=result.state,
        replacement_approval_id=replacement.id if replacement is not None else None,
    )


@router.get("/observability/summary")
async def observability_summary(
    hours: int = Query(default=24, ge=1, le=720),
    workspace_id: uuid.UUID | None = None,
    traffic_scope: TrafficScope = "all",
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await get_observability_summary(
        db, hours=hours, workspace_id=workspace_id, traffic_scope=traffic_scope
    )


@router.get("/observability/traces")
async def observability_traces(
    hours: int = Query(default=24, ge=1, le=720),
    workspace_id: uuid.UUID | None = None,
    traffic_scope: TrafficScope = "all",
    kind: Literal["all", "chat", "agent"] = "all",
    min_latency_ms: int | None = Query(default=None, ge=0),
    status_filter: str | None = Query(default=None, alias="status"),
    failover_only: bool = False,
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await list_observability_traces(
        db,
        hours=hours,
        workspace_id=workspace_id,
        traffic_scope=traffic_scope,
        kind=kind,
        min_latency_ms=min_latency_ms,
        status_filter=status_filter,
        failover_only=failover_only,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.get("/observability/traces/{kind}/{item_id}")
async def observability_trace_detail(
    kind: Literal["chat", "agent"],
    item_id: uuid.UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    detail = await get_observability_trace_detail(db, kind=kind, item_id=item_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Trace not found")
    return detail
