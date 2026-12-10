import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.knowledge_bases import grant_permission, revoke_permission
from app.api.v1.users import deactivate_user
from app.api.v1.workspaces import remove_member, transfer_ownership
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.knowledge_base import PermissionGrant
from app.schemas.workspace import WorkspaceOwnershipTransfer


@pytest.mark.asyncio
async def test_deactivate_user_locks_admin_governance_and_target_row() -> None:
    target_id = uuid.uuid4()
    target = SimpleNamespace(id=target_id, role="user", is_active=True)
    actor = SimpleNamespace(id=uuid.uuid4())
    db = AsyncMock(spec=AsyncSession)
    db.get.return_value = target

    with (
        patch("app.api.v1.users._lock_admin_governance", new=AsyncMock()) as lock,
        patch("app.api.v1.users.record_audit_log", new=AsyncMock()),
    ):
        await deactivate_user(target_id, user=actor, db=db)

    lock.assert_awaited_once_with(db)
    db.get.assert_awaited_once_with(User, target_id, with_for_update=True)
    assert target.is_active is False


@pytest.mark.asyncio
async def test_grant_and_revoke_serialize_owner_decisions_on_kb_row() -> None:
    kb_id = uuid.uuid4()
    target_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    kb = SimpleNamespace(id=kb_id, workspace_id=workspace_id)
    target = SimpleNamespace(id=target_id, is_demo=False)
    actor = SimpleNamespace(id=uuid.uuid4())

    grant_db = AsyncMock(spec=AsyncSession)
    grant_db.get.side_effect = [kb, target]
    grant_db.scalar.side_effect = [SimpleNamespace(role="member"), 2, None]
    with (
        patch("app.services.permission_service.require_kb_permission", new=AsyncMock()),
        patch("app.services.permission_service.record_audit_log", new=AsyncMock()),
    ):
        await grant_permission(
            kb_id,
            PermissionGrant(
                user_id=target_id,
                level="read",
                can_consume_ai=True,
            ),
            user=actor,
            db=grant_db,
        )

    assert grant_db.get.await_args_list[0].args == (KnowledgeBase, kb_id)
    assert grant_db.get.await_args_list[0].kwargs == {"with_for_update": True}
    added_permission = next(
        call.args[0]
        for call in grant_db.add.call_args_list
        if isinstance(call.args[0], Permission)
    )
    assert added_permission.can_consume_ai is True

    permission = Permission(
        user_id=target_id,
        knowledge_base_id=kb_id,
        level="read",
        can_consume_ai=True,
    )
    revoke_db = AsyncMock(spec=AsyncSession)
    revoke_db.get.side_effect = [kb, target]
    revoke_db.scalar.side_effect = [permission, 2]
    with (
        patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()),
        patch("app.api.v1.knowledge_bases.record_audit_log", new=AsyncMock()),
    ):
        await revoke_permission(kb_id, target_id, user=actor, db=revoke_db)

    assert revoke_db.get.await_args_list[0].args == (KnowledgeBase, kb_id)
    assert revoke_db.get.await_args_list[0].kwargs == {"with_for_update": True}
    assert "FOR UPDATE" in str(revoke_db.scalar.await_args_list[0].args[0])


@pytest.mark.asyncio
async def test_member_removal_locks_workspace_member_and_kbs_in_stable_order() -> None:
    workspace_id = uuid.uuid4()
    target_id = uuid.uuid4()
    kb_ids = [uuid.uuid4(), uuid.uuid4()]
    workspace = SimpleNamespace(id=workspace_id, owner_id=uuid.uuid4())
    target = SimpleNamespace(id=target_id, is_demo=False)
    member = SimpleNamespace(user_id=target_id, role="member")
    actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
    db = AsyncMock(spec=AsyncSession)
    db.get.side_effect = [workspace, target]
    db.scalar.side_effect = [member, 0]
    db.scalars.return_value = kb_ids

    with patch("app.api.v1.workspaces.record_audit_log", new=AsyncMock()):
        await remove_member(workspace_id, target_id, user=actor, db=db)

    db.get.assert_any_await(Workspace, workspace_id, with_for_update=True)
    member_statement = str(db.scalar.await_args_list[0].args[0])
    kb_statement = str(db.scalars.await_args.args[0])
    assert "FOR UPDATE" in member_statement
    assert "ORDER BY knowledge_bases.id ASC" in kb_statement
    assert "FOR UPDATE" in kb_statement


@pytest.mark.asyncio
async def test_transfer_demotes_previous_owner_before_promoting_target() -> None:
    workspace_id = uuid.uuid4()
    previous_owner = SimpleNamespace(id=uuid.uuid4(), role="user")
    target = SimpleNamespace(id=uuid.uuid4(), is_demo=False)
    workspace = SimpleNamespace(
        id=workspace_id,
        name="Team",
        owner_id=previous_owner.id,
        workspace_type="team",
        created_at=datetime.now(timezone.utc),
    )
    target_member = SimpleNamespace(user_id=target.id, role="member")
    previous_member = SimpleNamespace(user_id=previous_owner.id, role="owner")
    roles_seen_at_flush: list[tuple[str, str]] = []
    db = AsyncMock(spec=AsyncSession)
    db.get.side_effect = [workspace, target]
    db.scalar.side_effect = [target_member, previous_member]

    async def capture_flush() -> None:
        roles_seen_at_flush.append((previous_member.role, target_member.role))

    db.flush.side_effect = capture_flush
    with patch("app.api.v1.workspaces.record_audit_log", new=AsyncMock()):
        await transfer_ownership(
            workspace_id,
            WorkspaceOwnershipTransfer(user_id=target.id),
            user=previous_owner,
            db=db,
        )

    assert roles_seen_at_flush == [("admin", "member")]
    assert previous_member.role == "admin"
    assert target_member.role == "owner"
    assert workspace.owner_id == target.id
