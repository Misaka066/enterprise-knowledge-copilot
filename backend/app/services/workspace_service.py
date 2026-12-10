"""Workspace membership module."""
import uuid

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.workspace import Workspace, WorkspaceAiPolicy, WorkspaceMember
from app.api_errors import api_error

WORKSPACE_ROLES = ("owner", "admin", "member", "viewer")
MANAGE_ROLES = ("owner", "admin")


async def get_or_create_personal_workspace(db: AsyncSession, user_id: uuid.UUID) -> Workspace:
    workspace = await db.scalar(
        select(Workspace).where(
            Workspace.owner_id == user_id,
            Workspace.workspace_type == "personal",
        ).limit(1)
    )
    if workspace is not None:
        return workspace
    workspace = Workspace(name="个人工作区", owner_id=user_id, workspace_type="personal")
    db.add(workspace)
    await db.flush()
    db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user_id, role="owner"))
    db.add(WorkspaceAiPolicy(workspace_id=workspace.id))
    await db.flush()
    return workspace


async def require_workspace_role(
    db: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, roles: tuple[str, ...] = WORKSPACE_ROLES
) -> WorkspaceMember:
    member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
    )
    if member is None or member.role not in roles:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "workspace_access_denied",
            "您没有执行此工作区操作所需的权限。",
        )
    return member
