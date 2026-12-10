import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import api_error
from app.db import get_db
from app.deps import get_current_user
from app.models.knowledge_base import KnowledgeBase
from app.models.model_cost import ModelCostEntry
from app.models.permission import Permission
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceAiPolicy, WorkspaceMember
from app.schemas.workspace import (
    BudgetOverrideRequest, WorkspaceAiPolicyOut, WorkspaceAiPolicyUpdate, WorkspaceCreate, WorkspaceUpdate,
    WorkspaceMemberOut, WorkspaceMemberUpsert, WorkspaceOut, WorkspaceOwnershipTransfer,
)
from app.services.audit_service import record_audit_log
from app.services.workspace_ai_policy import (
    WorkspacePolicyError,
    create_workspace_budget_override,
    get_workspace_policy,
    update_workspace_ai_policy,
)
from app.services.workspace_service import MANAGE_ROLES, require_workspace_role
from app.services.demo_scope import resolve_demo_scope

router = APIRouter(prefix="/workspaces")


def _require_non_demo(user: User) -> None:
    if getattr(user, "is_demo", False):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "demo_capability_denied",
            "演示会话不能修改工作区。",
        )


def _require_platform_admin(user: User) -> None:
    """Keep provider and workspace budget controls off ordinary accounts."""

    _require_non_demo(user)
    if user.role != "admin":
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "admin_required",
            "需要平台管理员权限。",
        )


@router.get("", response_model=list[WorkspaceOut])
async def list_workspaces(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if getattr(user, "is_demo", False):
        scope = await resolve_demo_scope(db, user.id)
        if scope is None:
            return []
        workspace = await db.get(Workspace, scope.workspace_id)
        if workspace is None:
            return []
        return [
            {
                **WorkspaceOut.model_validate(workspace).model_dump(),
                "current_user_role": "viewer",
            }
        ]
    if user.role == "admin":
        rows = list(await db.scalars(select(Workspace).where(Workspace.workspace_type != "evaluation").order_by(Workspace.created_at.desc())))
        return [
            {**WorkspaceOut.model_validate(row).model_dump(), "current_user_role": "platform_admin"}
            for row in rows
        ]
    rows = (
        await db.execute(
            select(Workspace, WorkspaceMember.role)
            .join(WorkspaceMember)
            .where(WorkspaceMember.user_id == user.id, Workspace.workspace_type != "evaluation")
        )
    ).all()
    return [
        {**WorkspaceOut.model_validate(workspace).model_dump(), "current_user_role": role}
        for workspace, role in rows
    ]


@router.post("", response_model=WorkspaceOut, status_code=status.HTTP_201_CREATED)
async def create_workspace(payload: WorkspaceCreate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _require_non_demo(user)
    workspace = Workspace(name=payload.name, owner_id=user.id, workspace_type="team")
    db.add(workspace)
    await db.flush()
    db.add_all([WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role="owner"), WorkspaceAiPolicy(workspace_id=workspace.id)])
    await record_audit_log(db, actor_id=user.id, action="workspace.created", resource_type="workspace", resource_id=workspace.id, commit=False)
    await db.commit()
    return {**WorkspaceOut.model_validate(workspace).model_dump(), "current_user_role": "owner"}


@router.patch("/{workspace_id}", response_model=WorkspaceOut)
async def update_workspace(
    workspace_id: uuid.UUID,
    payload: WorkspaceUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    _require_non_demo(user)
    workspace = await db.get(Workspace, workspace_id)
    if workspace is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found")
    if user.role != "admin":
        await require_workspace_role(db, workspace_id, user.id, MANAGE_ROLES)
    workspace.name = payload.name.strip()
    await record_audit_log(
        db,
        actor_id=user.id,
        action="workspace.renamed",
        resource_type="workspace",
        resource_id=workspace.id,
        metadata={"name": workspace.name},
        commit=False,
    )
    await db.commit()
    current_role = "platform_admin" if user.role == "admin" else (
        await require_workspace_role(db, workspace_id, user.id)
    ).role
    return {**WorkspaceOut.model_validate(workspace).model_dump(), "current_user_role": current_role}


@router.get("/{workspace_id}/members", response_model=list[WorkspaceMemberOut])
async def list_members(workspace_id: uuid.UUID, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _require_non_demo(user)
    if user.role != "admin":
        await require_workspace_role(db, workspace_id, user.id)
    rows = (
        await db.execute(
            select(WorkspaceMember, User)
            .join(User, User.id == WorkspaceMember.user_id)
            .where(WorkspaceMember.workspace_id == workspace_id)
            .order_by(User.email.asc())
        )
    ).all()
    return [
        WorkspaceMemberOut(
            user_id=member.user_id,
            email=target.email,
            display_name=target.display_name,
            role=member.role,
        )
        for member, target in rows
    ]


@router.put("/{workspace_id}/members", response_model=WorkspaceMemberOut)
async def upsert_member(workspace_id: uuid.UUID, payload: WorkspaceMemberUpsert, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _require_non_demo(user)
    workspace = (
        await db.get(Workspace, workspace_id, with_for_update=True)
        if isinstance(db, AsyncSession)
        else await db.get(Workspace, workspace_id)
    )
    if workspace is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    if user.role != "admin":
        await require_workspace_role(db, workspace_id, user.id, MANAGE_ROLES)
    if payload.user_id is not None:
        target = await db.get(User, payload.user_id)
    else:
        target = await db.scalar(select(User).where(User.email == payload.email))
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if getattr(target, "is_demo", False):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "demo_capability_denied",
            "演示用户不能加入其他工作区。",
        )
    if target.id == workspace.owner_id and payload.role != "owner":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="workspace_owner_role_required",
        )
    if target.id != workspace.owner_id and payload.role == "owner":
        # Ownership is represented both by Workspace.owner_id and the member
        # role.  A dedicated audited transfer flow is required to update both.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="workspace_owner_transfer_required",
        )
    member_stmt = select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == workspace_id,
        WorkspaceMember.user_id == target.id,
    )
    if isinstance(db, AsyncSession):
        member_stmt = member_stmt.with_for_update()
    member = await db.scalar(member_stmt)
    if member is None:
        member = WorkspaceMember(workspace_id=workspace_id, user_id=target.id, role=payload.role)
        db.add(member)
    else:
        member.role = payload.role
    await record_audit_log(
        db, actor_id=user.id, action="workspace.member_upserted", resource_type="workspace",
        resource_id=workspace_id, metadata={"user_id": str(target.id), "role": payload.role}, commit=False,
    )
    await db.commit()
    return WorkspaceMemberOut(
        user_id=member.user_id,
        email=target.email,
        display_name=target.display_name,
        role=member.role,
    )


@router.delete("/{workspace_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    _require_non_demo(user)
    workspace = (
        await db.get(Workspace, workspace_id, with_for_update=True)
        if isinstance(db, AsyncSession)
        else await db.get(Workspace, workspace_id)
    )
    if workspace is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    # 平台 admin 与工作区 owner/admin 可移除成员；任何成员可自助退出。
    if user.role != "admin" and user.id != user_id:
        await require_workspace_role(db, workspace_id, user.id, MANAGE_ROLES)
    target_user = await db.get(User, user_id)
    if target_user is not None and getattr(target_user, "is_demo", False):
        scope = await resolve_demo_scope(db, target_user.id)
        if scope is not None and scope.workspace_id == workspace_id:
            raise api_error(
                status.HTTP_403_FORBIDDEN,
                "demo_capability_denied",
                "不能移除系统维护的演示工作区成员关系。",
            )
    member_stmt = select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == workspace_id,
        WorkspaceMember.user_id == user_id,
    )
    if isinstance(db, AsyncSession):
        member_stmt = member_stmt.with_for_update()
    member = await db.scalar(member_stmt)
    if member is None:
        raise api_error(
            status.HTTP_404_NOT_FOUND,
            "workspace_member_not_found",
            "该用户不是当前工作区成员。",
        )
    if user_id == workspace.owner_id:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "workspace_owner_transfer_required",
            "工作区所有者不能被移除或退出，请先转移所有权。",
        )
    if isinstance(db, AsyncSession):
        # Stable ordering avoids lock-order inversions when two governance
        # operations touch several KBs in the same workspace.
        locked_kb_ids = list(
            await db.scalars(
                select(KnowledgeBase.id)
                .where(KnowledgeBase.workspace_id == workspace_id)
                .order_by(KnowledgeBase.id.asc())
                .with_for_update()
            )
        )
        workspace_kb_ids = locked_kb_ids
    else:
        # Narrow test doubles do not implement ``scalars``; preserve a
        # subquery-shaped boundary for their behavioral assertions.
        workspace_kb_ids = select(KnowledgeBase.id).where(
            KnowledgeBase.workspace_id == workspace_id
        )
    owned_kb_ids = select(Permission.knowledge_base_id).where(
        Permission.user_id == user_id,
        Permission.level == "owner",
        Permission.knowledge_base_id.in_(workspace_kb_ids),
    )
    sole_owner_kbs = await db.scalar(
        select(func.count()).select_from(
            select(Permission.knowledge_base_id)
            .where(
                Permission.knowledge_base_id.in_(owned_kb_ids),
                Permission.level == "owner",
            )
            .group_by(Permission.knowledge_base_id)
            .having(func.count() == 1)
            .subquery()
        )
    )
    if int(sole_owner_kbs or 0) > 0:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "workspace_member_kb_owner_transfer_required",
            "该成员仍是本工作区内知识库的唯一所有者，请先转移这些知识库的所有权。",
        )
    # 成员资格是 KB 访问的前提（deps.require_kb_permission），移除时同步清理
    # 其在本工作区所有 KB 的权限行，避免重复加入时权限悄悄复活。
    await db.execute(
        delete(Permission).where(
            Permission.user_id == user_id,
            Permission.knowledge_base_id.in_(workspace_kb_ids),
        )
    )
    await db.delete(member)
    await record_audit_log(
        db,
        actor_id=user.id,
        action="workspace.member_removed",
        resource_type="workspace",
        resource_id=workspace_id,
        metadata={"user_id": str(user_id), "self_leave": user.id == user_id},
        commit=False,
    )
    await db.commit()


@router.post("/{workspace_id}/transfer-ownership", response_model=WorkspaceOut)
async def transfer_ownership(
    workspace_id: uuid.UUID,
    payload: WorkspaceOwnershipTransfer,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_non_demo(user)
    workspace = (
        await db.get(Workspace, workspace_id, with_for_update=True)
        if isinstance(db, AsyncSession)
        else await db.get(Workspace, workspace_id)
    )
    if workspace is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    # 所有权同时体现在 Workspace.owner_id 与成员角色上；这里是唯一同时更新
    # 两者的审计入口（upsert_member 会拒绝直接设置第二个 owner）。
    if user.role != "admin" and user.id != workspace.owner_id:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "workspace_owner_required",
            "只有工作区所有者或平台管理员可以转移所有权。",
        )
    # 每个用户至多拥有一个 personal 工作区；个人工作区没有合并或改造语义，
    # 因而不能像团队工作区一样转移给另一个成员。
    if workspace.workspace_type == "personal":
        raise api_error(
            status.HTTP_409_CONFLICT,
            "personal_workspace_ownership_transfer_forbidden",
            "个人工作区不支持转移所有权。",
        )
    target = await db.get(User, payload.user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if getattr(target, "is_demo", False):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "demo_capability_denied",
            "不能将工作区所有权转移给演示用户。",
        )
    if target.id == workspace.owner_id:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "workspace_owner_unchanged",
            "该用户已经是工作区所有者。",
        )
    target_member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == target.id,
        ).with_for_update()
    )
    if target_member is None:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "workspace_membership_required",
            "只能将所有权转移给当前工作区成员。",
        )
    previous_owner_id = workspace.owner_id
    previous_owner_member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == previous_owner_id,
        ).with_for_update()
    )
    if previous_owner_member is not None:
        previous_owner_member.role = "admin"
        # The partial unique index permits at most one owner role. Flush the
        # demotion before promoting the new owner so PostgreSQL never observes
        # two owner rows within the statement sequence.
        if isinstance(db, AsyncSession):
            await db.flush()
    target_member.role = "owner"
    workspace.owner_id = target.id
    await record_audit_log(
        db,
        actor_id=user.id,
        action="workspace.ownership_transferred",
        resource_type="workspace",
        resource_id=workspace_id,
        metadata={
            "previous_owner_id": str(previous_owner_id),
            "new_owner_id": str(target.id),
        },
        commit=False,
    )
    await db.commit()
    current_role = (
        "platform_admin"
        if user.role == "admin"
        else "owner"
        if user.id == target.id
        else "admin"
    )
    return {
        **WorkspaceOut.model_validate(workspace).model_dump(),
        "current_user_role": current_role,
    }


@router.get("/{workspace_id}/ai-policy", response_model=WorkspaceAiPolicyOut)
async def get_ai_policy(workspace_id: uuid.UUID, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _require_platform_admin(user)
    return await get_workspace_policy(db, workspace_id)


@router.put("/{workspace_id}/ai-policy", response_model=WorkspaceAiPolicyOut)
async def update_ai_policy(workspace_id: uuid.UUID, payload: WorkspaceAiPolicyUpdate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _require_platform_admin(user)
    try:
        return await update_workspace_ai_policy(
            db,
            workspace_id=workspace_id,
            payload=payload,
            actor_id=user.id,
        )
    except WorkspacePolicyError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": exc.code, "message": exc.message},
        ) from exc


@router.post("/{workspace_id}/ai-policy/overrides", response_model=WorkspaceAiPolicyOut)
async def create_budget_override(workspace_id: uuid.UUID, payload: BudgetOverrideRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _require_platform_admin(user)
    return await create_workspace_budget_override(
        db,
        workspace_id=workspace_id,
        actor_id=user.id,
        reason=payload.reason,
    )


@router.get("/{workspace_id}/costs")
async def workspace_costs(
    workspace_id: uuid.UUID,
    date_from: date | None = None,
    date_to: date | None = None,
    user_id: uuid.UUID | None = None,
    model: str | None = None,
    purpose: str | None = None,
    agent_run_id: uuid.UUID | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_platform_admin(user)
    filters = [ModelCostEntry.workspace_id == workspace_id]
    if date_from:
        filters.append(ModelCostEntry.budget_date >= date_from)
    if date_to:
        filters.append(ModelCostEntry.budget_date <= date_to)
    if user_id:
        filters.append(ModelCostEntry.user_id == user_id)
    if model:
        filters.append(ModelCostEntry.model == model)
    if purpose:
        filters.append(ModelCostEntry.purpose == purpose)
    if agent_run_id:
        filters.append(ModelCostEntry.agent_run_id == agent_run_id)
    rows = await db.execute(
        select(
            ModelCostEntry.budget_date, ModelCostEntry.purpose, ModelCostEntry.model, ModelCostEntry.user_id,
            ModelCostEntry.agent_run_id, ModelCostEntry.currency, ModelCostEntry.billing_mode,
            ModelCostEntry.cost_basis, func.sum(ModelCostEntry.actual_cost).label("cost"),
            func.sum(ModelCostEntry.reserved_cost).label("reserved"), func.count().label("calls"),
        ).where(*filters).group_by(
            ModelCostEntry.budget_date, ModelCostEntry.purpose, ModelCostEntry.model, ModelCostEntry.user_id,
            ModelCostEntry.agent_run_id, ModelCostEntry.currency, ModelCostEntry.billing_mode,
            ModelCostEntry.cost_basis,
        )
    )
    return {"workspace_id": str(workspace_id), "items": [{"date": str(bucket_date), "purpose": row_purpose, "model": row_model, "user_id": str(row_user_id) if row_user_id else None, "agent_run_id": str(row_agent_run_id) if row_agent_run_id else None, "currency": currency, "billing_mode": billing_mode, "cost_basis": cost_basis, "cost": float(cost or 0), "reserved": float(reserved or 0), "calls": calls} for bucket_date, row_purpose, row_model, row_user_id, row_agent_run_id, currency, billing_mode, cost_basis, cost, reserved, calls in rows.all()]}
