"""KB / workspace permission workflows.

finding-13: handlers in api/v1/knowledge_bases.py and api/v1/workspaces.py
duplicated the same pattern (KB row lock → ACL check → user lookup →
workspace-membership check → owner count → upsert → audit → commit) across
multiple endpoints, with subtle drift between them. Centralising the grant
flow here keeps the state machine in one place; HTTP handlers stay thin and
only translate errors to status codes.
"""
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import api_error
from app.deps import require_kb_permission
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.user import User
from app.models.workspace import WorkspaceMember
from app.services.audit_service import record_audit_log

from fastapi import HTTPException, status


async def grant_kb_permission(
    db: AsyncSession,
    *,
    kb_id: uuid.UUID,
    target_user_id: uuid.UUID,
    level: str,
    can_consume_ai: bool | None,
    actor: User,
) -> dict:
    """Grant or update one KB permission.

    Locks the KB row, validates actor ACL, target user, and workspace
    membership, then upserts the Permission row and writes an audit log.

    Returns ``{"user_id", "level", "can_consume_ai"}`` on success. Raises
    HTTPException / api_error for caller-visible failures.
    """
    kb = (
        await db.get(KnowledgeBase, kb_id, with_for_update=True)
        if isinstance(db, AsyncSession)
        else await db.get(KnowledgeBase, kb_id)
    )
    if kb is None or kb.workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge base workspace not found",
        )
    # All owner-count decisions for a KB serialize on the KB row. Permission
    # checks intentionally happen after the lock so authorization and mutation
    # observe the same governance state.
    await require_kb_permission(kb_id, actor, db, levels=("owner",))
    target_user = await db.get(User, target_user_id)
    if target_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if getattr(target_user, "is_demo", False):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "demo_capability_denied",
            "演示用户只能使用系统维护的只读知识库权限。",
        )
    workspace_member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == kb.workspace_id,
            WorkspaceMember.user_id == target_user_id,
        )
    )
    if workspace_member is None:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "workspace_membership_required",
            "只能向当前工作区成员授予知识库权限。",
        )
    current_owner_count = await db.scalar(
        select(func.count()).select_from(Permission).where(
            Permission.knowledge_base_id == kb_id,
            Permission.level == "owner",
        )
    )
    existing_stmt = select(Permission).where(
        Permission.user_id == target_user_id,
        Permission.knowledge_base_id == kb_id,
    )
    if isinstance(db, AsyncSession):
        existing_stmt = existing_stmt.with_for_update()
    existing = await db.scalar(existing_stmt)
    if (
        existing is not None
        and existing.level == "owner"
        and level != "owner"
        and int(current_owner_count or 0) <= 1
    ):
        raise api_error(
            status.HTTP_400_BAD_REQUEST,
            "last_owner_required",
            "知识库必须保留至少一名所有者。",
        )
    if existing is not None:
        old_level = existing.level
        old_can_consume_ai = bool(getattr(existing, "can_consume_ai", False))
        existing.level = level
        new_can_consume_ai = (
            can_consume_ai if can_consume_ai is not None else old_can_consume_ai
        )
        existing.can_consume_ai = new_can_consume_ai
    else:
        old_level = None
        old_can_consume_ai = None
        new_can_consume_ai = bool(can_consume_ai)
        db.add(
            Permission(
                user_id=target_user_id,
                knowledge_base_id=kb_id,
                level=level,
                can_consume_ai=new_can_consume_ai,
            )
        )
    await record_audit_log(
        db,
        actor_id=actor.id,
        action="permission.grant",
        resource_type="knowledge_base",
        resource_id=kb_id,
        metadata={
            "target_user_id": str(target_user_id),
            "old_level": old_level,
            "new_level": level,
            "old_can_consume_ai": old_can_consume_ai,
            "new_can_consume_ai": new_can_consume_ai,
        },
        commit=False,
    )
    await db.commit()
    return {
        "user_id": str(target_user_id),
        "level": level,
        "can_consume_ai": new_can_consume_ai,
    }
