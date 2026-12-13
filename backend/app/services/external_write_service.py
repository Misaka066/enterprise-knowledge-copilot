"""Lifecycle and reconciliation rules for externally-visible agent writes."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.tools import sanitize_tool_data
from app.config import settings
from app.models.agent import AgentRun, AgentStep, Approval, ExternalWriteOperation
from app.observability.metrics import observe_external_write_indeterminate
from app.services.ticket_service import TicketAdapter, WriteReconciliation


class ExternalWriteReconciliationError(RuntimeError):
    pass


def canonical_request_hash(arguments: dict[str, Any]) -> str:
    encoded = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


async def create_external_write_operation(
    db: AsyncSession,
    *,
    run: AgentRun,
    step: AgentStep,
    approval: Approval,
    provider: str,
    request_arguments: dict[str, Any] | None = None,
) -> ExternalWriteOperation:
    operation = ExternalWriteOperation(
        agent_run_id=run.id,
        agent_step_id=step.id,
        approval_id=approval.id,
        provider=provider,
        operation=step.tool_name,
        status="prepared",
        request_hash=canonical_request_hash(request_arguments if request_arguments is not None else step.arguments or {}),
        idempotency_key=approval.idempotency_key,
        result={},
    )
    db.add(operation)
    await db.flush()
    return operation


async def operation_for_approval(
    db: AsyncSession, approval_id: uuid.UUID
) -> ExternalWriteOperation | None:
    return await db.scalar(
        select(ExternalWriteOperation).where(ExternalWriteOperation.approval_id == approval_id)
    )


def mark_inflight(operation: ExternalWriteOperation) -> None:
    if operation.status != "prepared":
        raise ExternalWriteReconciliationError("external_write_invalid_transition")
    operation.status = "inflight"


def mark_succeeded(
    operation: ExternalWriteOperation, *, result: dict[str, Any], external_id: str | None
) -> None:
    operation.status = "succeeded"
    operation.external_id = external_id or operation.external_id
    operation.result = dict(result)
    operation.reconciliation_note = None


def mark_indeterminate(operation: ExternalWriteOperation, *, note: str) -> None:
    if operation.status != "indeterminate":
        observe_external_write_indeterminate(tool=operation.operation)
    operation.status = "indeterminate"
    operation.reconciliation_note = note[:500]


def _reapproval_key(operation: ExternalWriteOperation) -> str:
    value = f"{operation.id}:{datetime.now(timezone.utc).isoformat()}"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def reconcile_external_write(
    db: AsyncSession,
    *,
    operation: ExternalWriteOperation,
    run: AgentRun,
    step: AgentStep,
    approval: Approval,
    execution_arguments: dict[str, Any],
    adapter: TicketAdapter,
) -> tuple[WriteReconciliation, Approval | None]:
    """查询外部写入的不确定结果，禁止在对账中重发写入。

    验证冻结参数哈希后调用适配器查询；已成功则同步审计状态，
    确认未发生才创建等待人工再次批准的步骤。调用方持锁并负责提交事务。"""
    if operation.status not in {"inflight", "indeterminate"}:
        raise ExternalWriteReconciliationError("external_write_not_reconcilable")
    if (operation.agent_run_id != run.id or operation.agent_step_id != step.id
            or operation.approval_id != approval.id or step.agent_run_id != run.id
            or approval.agent_run_id != run.id or approval.agent_step_id != step.id
            or operation.idempotency_key != approval.idempotency_key
            or operation.operation != step.tool_name):
        raise ExternalWriteReconciliationError("external_write_scope_mismatch")
    if canonical_request_hash(execution_arguments) != operation.request_hash:
        raise ExternalWriteReconciliationError("external_write_payload_integrity_failed")
    # The admin endpoint may load the aggregate without collections. Avoid
    # implicit async lazy loads while rebuilding its summary after reconciliation.
    missing = inspect(run).unloaded.intersection({"steps", "approvals"})
    if missing and isinstance(db, AsyncSession):
        await db.refresh(run, attribute_names=list(missing))
    result = await adapter.reconcile_write(
        db=db,
        knowledge_base_id=run.knowledge_base_id,
        operation=operation.operation,
        arguments=execution_arguments,
        idempotency_key=operation.idempotency_key,
        external_id=operation.external_id,
    )
    now = datetime.now(timezone.utc)
    from app.services.agent_run_service import refresh_reconciled_task

    if result.state == "succeeded":
        operation.status = "reconciled"
        operation.result = sanitize_tool_data(dict(result.ticket or {}))
        operation.external_id = str((result.ticket or {}).get("key") or operation.external_id or "") or None
        operation.reconciliation_note = result.note[:500]
        operation.reconciled_at = now
        approval.status = "approved"
        step.status = "completed"
        step.result = {"ticket": dict(operation.result), "reconciled": True}
        step.error = None
        step.execution_payload = None
        # Do not auto-run later steps as an administrator: a reconciliation is
        # evidence collection, not a new end-user execution authorization.
        run.status = "failed"
        run.error = "external_write_reconciled"
        await refresh_reconciled_task(db, run=run, state=result.state)
        return result, None
    if result.state == "not_found":
        operation.status = "reconciled"
        operation.reconciliation_note = result.note[:500]
        operation.reconciled_at = now
        if not step.execution_payload:
            raise ExternalWriteReconciliationError("approval_payload_expired")
        next_sequence = await db.scalar(
            select(func.coalesce(func.max(AgentStep.sequence), 0)).where(
                AgentStep.agent_run_id == run.id
            )
        )
        replacement_step = AgentStep(
            agent_run_id=run.id,
            sequence=int(next_sequence or 0) + 1,
            tool_name=step.tool_name,
            status="awaiting_approval",
            # The payload is an already-authorized immutable request. It is
            # copied only so a new, explicit human approval can execute it.
            execution_payload=step.execution_payload,
            arguments=dict(step.arguments or {}),
            result={},
        )
        db.add(replacement_step)
        await db.flush()
        replacement = Approval(
            agent_run_id=run.id,
            agent_step_id=replacement_step.id,
            requester_id=approval.requester_id,
            # Reconciliation creates a new pending approval, but it must keep
            # the original governance assignment. Otherwise the actor gate
            # turns an assigned/self-approved reapproval into an orphan that
            # only a platform admin can decide.
            approver_id=approval.approver_id,
            self_approval=bool(approval.self_approval),
            # A replacement is a fresh pending decision. Give it the same
            # configured TTL as approvals created by _queue_approval instead
            # of inheriting a missing/expired legacy deadline.
            expires_at=now + timedelta(hours=settings.approval_ttl_hours),
            status="pending",
            idempotency_key=_reapproval_key(operation),
        )
        db.add(replacement)
        await db.flush()
        await create_external_write_operation(
            db,
            run=run,
            step=replacement_step,
            approval=replacement,
            provider=operation.provider,
            request_arguments=execution_arguments,
        )
        # Keep the original attempt as evidence but remove its now-duplicated
        # encrypted payload. The replacement owns the only executable copy.
        approval.status = "failed"
        step.status = "failed"
        step.error = "external_write_not_found_reapproval_required"
        step.execution_payload = None
        run.status = "awaiting_approval"
        run.error = None
        run.steps.append(replacement_step)
        run.approvals.append(replacement)
        await refresh_reconciled_task(db, run=run, state=result.state)
        return result, replacement
    mark_indeterminate(operation, note=result.note)
    # A worker may have disappeared after recording an inflight request.
    # Freeze the approval just as the synchronous timeout handler does.
    if run.status != "failed":
        approval.status = step.status = run.status = "failed"
        step.error = run.error = "tool_failed"
    operation.reconciled_at = now
    await refresh_reconciled_task(db, run=run, state=result.state)
    return result, None
