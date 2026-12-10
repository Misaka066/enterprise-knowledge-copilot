import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import AuthContext, ensure_demo_capability, get_auth_context
from app.models.memory import Memory, MemorySuppression
from app.schemas.memory import MemoryOut
from app.services.memory_service import (
    _lock_memory_key,
    activate_due_preferences,
    confirm_memory,
    suppression_fingerprints,
)
from app.services.audit_service import record_audit_log
from app.services.workspace_service import MANAGE_ROLES, require_workspace_role

router = APIRouter(prefix="/memories")


@router.get("", response_model=list[MemoryOut])
async def list_memories(
    workspace_id: uuid.UUID | None = None,
    state: Literal["active", "pending_conflict", "visible"] = "active",
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    if context.is_demo:
        return []
    user = context.user
    if workspace_id and user.role != "admin":
        await require_workspace_role(db, workspace_id, user.id)
    if await activate_due_preferences(db, user.id, datetime.now(timezone.utc)):
        await db.commit()
    condition = (Memory.scope == "global_private") & (Memory.owner_id == user.id)
    if workspace_id:
        condition = or_(
            condition, and_(Memory.scope == "workspace_shared", Memory.workspace_id == workspace_id)
        )
    status_condition = (
        Memory.status.in_(["active", "pending_conflict", "scheduled"])
        if state == "visible"
        else Memory.status == state
    )
    stmt = select(Memory).where(condition, status_condition)
    return list(await db.scalars(stmt.order_by(Memory.created_at.desc())))


@router.post("/{memory_id}/reject", response_model=MemoryOut)
async def reject_memory(
    memory_id: uuid.UUID,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    ensure_demo_capability(context, "memory")
    user = context.user
    memory = await db.get(Memory, memory_id)
    if memory is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    # Private memories are private even from platform administrators.  Any
    # compliance access requires a separately designed and audited workflow.
    if memory.scope == "global_private" and memory.owner_id != user.id:
        raise HTTPException(status_code=403, detail="Memory forbidden")
    if memory.scope == "workspace_shared" and user.role != "admin":
        await require_workspace_role(db, memory.workspace_id, user.id, MANAGE_ROLES)
    await _lock_memory_key(
        db,
        scope=memory.scope,
        key=memory.memory_key,
        owner_id=memory.owner_id,
        workspace_id=memory.workspace_id,
    )
    if isinstance(db, AsyncSession):
        await db.refresh(memory)
    for fingerprint in sorted(suppression_fingerprints(memory)):
        conditions = [
            MemorySuppression.scope == memory.scope,
            MemorySuppression.owner_id == memory.owner_id,
            MemorySuppression.workspace_id == memory.workspace_id,
            MemorySuppression.fingerprint == fingerprint,
        ]
        if await db.scalar(select(MemorySuppression).where(*conditions)) is None:
            db.add(
                MemorySuppression(
                    scope=memory.scope,
                    owner_id=memory.owner_id,
                    workspace_id=memory.workspace_id,
                    fingerprint=fingerprint,
                )
            )
    memory.status = "rejected"
    memory.value = ""
    memory.metadata_json = {}
    await record_audit_log(
        db,
        actor_id=user.id,
        action="memory.rejected",
        resource_type="memory",
        resource_id=memory.id,
        metadata={"scope": memory.scope},
        commit=False,
    )
    await db.commit()
    return memory


@router.post("/{memory_id}/confirm", response_model=MemoryOut)
async def confirm_pending_memory(
    memory_id: uuid.UUID,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    ensure_demo_capability(context, "memory")
    memory = await db.get(Memory, memory_id)
    if memory is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    user = context.user
    if memory.scope == "global_private" and memory.owner_id != user.id:
        raise HTTPException(status_code=403, detail="Memory forbidden")
    if memory.scope == "workspace_shared" and user.role != "admin":
        await require_workspace_role(db, memory.workspace_id, user.id, MANAGE_ROLES)
    try:
        await confirm_memory(db, memory, actor_id=user.id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await db.commit()
    return memory


@router.delete("/{memory_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_memory(
    memory_id: uuid.UUID,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    ensure_demo_capability(context, "memory")
    user = context.user
    memory = await db.get(Memory, memory_id)
    if memory is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    if memory.scope == "global_private" and memory.owner_id == user.id:
        pass
    elif memory.scope == "workspace_shared" and user.role != "admin":
        await require_workspace_role(db, memory.workspace_id, user.id, MANAGE_ROLES)
    elif memory.scope == "global_private":
        raise HTTPException(status_code=403, detail="Memory forbidden")
    elif user.role != "admin":
        raise HTTPException(status_code=403, detail="Memory forbidden")
    memory_scope = memory.scope
    await db.delete(memory)
    await record_audit_log(
        db,
        actor_id=user.id,
        action="memory.deleted",
        resource_type="memory",
        resource_id=memory.id,
        metadata={"scope": memory_scope},
        commit=False,
    )
    await db.commit()


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def clear_private_memories(
    scope: str = Query("global_private"),
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    ensure_demo_capability(context, "memory")
    user = context.user
    if scope != "global_private":
        raise HTTPException(status_code=422, detail="Only global_private can be bulk cleared here")
    result = await db.execute(
        delete(Memory).where(
            Memory.scope == "global_private",
            Memory.owner_id == user.id,
        )
    )
    await record_audit_log(
        db,
        actor_id=user.id,
        action="memory.private_cleared",
        resource_type="memory",
        metadata={"scope": scope, "deleted_count": int(result.rowcount or 0)},
        commit=False,
    )
    await db.commit()
