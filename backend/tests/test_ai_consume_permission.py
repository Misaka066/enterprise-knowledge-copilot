import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.api.v1.knowledge_bases import grant_permission, list_permissions
from app.deps import require_kb_ai_consume
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.user import User
from app.schemas.knowledge_base import PermissionGrant


@pytest.mark.asyncio
async def test_ai_consume_requires_explicit_capability() -> None:
    kb_id = uuid.uuid4()
    user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
    permission = Permission(
        user_id=user.id,
        knowledge_base_id=kb_id,
        level="write",
        can_consume_ai=False,
    )
    db = SimpleNamespace(scalar=AsyncMock(return_value=permission))

    with patch("app.deps.require_kb_permission", new=AsyncMock()) as require_access:
        with pytest.raises(HTTPException) as raised:
            await require_kb_ai_consume(kb_id, user, db)

    assert raised.value.status_code == 403
    assert raised.value.detail["code"] == "ai_consume_permission_required"
    require_access.assert_awaited_once_with(kb_id, user, db)


@pytest.mark.asyncio
async def test_read_grant_can_consume_ai_when_capability_is_present() -> None:
    kb_id = uuid.uuid4()
    user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
    permission = Permission(
        user_id=user.id,
        knowledge_base_id=kb_id,
        level="read",
        can_consume_ai=True,
    )
    db = SimpleNamespace(scalar=AsyncMock(return_value=permission))

    with patch("app.deps.require_kb_permission", new=AsyncMock()) as require_access:
        await require_kb_ai_consume(kb_id, user, db)

    require_access.assert_awaited_once_with(kb_id, user, db)


@pytest.mark.asyncio
async def test_platform_admin_bypasses_ai_capability_after_base_access_check() -> None:
    kb_id = uuid.uuid4()
    user = SimpleNamespace(id=uuid.uuid4(), role="admin", is_demo=False)
    db = SimpleNamespace(scalar=AsyncMock())

    with patch("app.deps.require_kb_permission", new=AsyncMock()) as require_access:
        await require_kb_ai_consume(kb_id, user, db)

    require_access.assert_awaited_once_with(kb_id, user, db)
    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_ai_capability_does_not_bypass_base_kb_access() -> None:
    kb_id = uuid.uuid4()
    user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
    denied = HTTPException(status_code=403, detail={"code": "workspace_access_denied"})
    db = SimpleNamespace(scalar=AsyncMock())

    with patch(
        "app.deps.require_kb_permission",
        new=AsyncMock(side_effect=denied),
    ):
        with pytest.raises(HTTPException) as raised:
            await require_kb_ai_consume(kb_id, user, db)

    assert raised.value.detail["code"] == "workspace_access_denied"
    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_grant_preserves_unspecified_ai_capability_and_list_returns_it() -> None:
    kb_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    target = User(
        id=uuid.uuid4(),
        email="analyst@example.com",
        display_name="Analyst",
        hashed_password="hash",
        role="user",
    )
    permission = Permission(
        user_id=target.id,
        knowledge_base_id=kb_id,
        level="write",
        can_consume_ai=True,
    )

    class Session:
        def __init__(self) -> None:
            self.scalar_results = [SimpleNamespace(role="member"), 2, permission]

        async def get(self, model, object_id):
            if model is KnowledgeBase:
                return SimpleNamespace(id=kb_id, workspace_id=workspace_id)
            if model is User:
                return target
            return None

        async def scalar(self, statement):
            return self.scalar_results.pop(0)

        async def execute(self, statement):
            return SimpleNamespace(all=lambda: [(permission, target)])

        async def commit(self):
            return None

        def add(self, item):
            return None

    db = Session()
    actor = SimpleNamespace(id=uuid.uuid4())
    with (
        patch("app.services.permission_service.require_kb_permission", new=AsyncMock()),
        patch("app.services.permission_service.record_audit_log", new=AsyncMock()),
        patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()),
        patch("app.api.v1.knowledge_bases.record_audit_log", new=AsyncMock()),
    ):
        result = await grant_permission(
            kb_id,
            PermissionGrant(user_id=target.id, level="read"),
            user=actor,
            db=db,
        )
        listed = await list_permissions(kb_id, user=actor, db=db)

    assert permission.level == "read"
    assert permission.can_consume_ai is True
    assert result["can_consume_ai"] is True
    assert listed[0].can_consume_ai is True
