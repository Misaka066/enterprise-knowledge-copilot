import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.api.v1.chat import _require_workspace_access
from app.api.v1.knowledge_bases import delete_kb, grant_permission
from app.api.v1.workspaces import upsert_member
from app.deps import accessible_kb_ids, require_kb_permission
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.knowledge_base import PermissionGrant
from app.schemas.workspace import WorkspaceMemberUpsert


class _ScopeResult:
    def __init__(self, row):
        self.row = row

    def one_or_none(self):
        return self.row


class _ScopeSession:
    def __init__(self, workspace_id: uuid.UUID, kb_id: uuid.UUID) -> None:
        self.workspace_id = workspace_id
        self.kb_id = kb_id

    async def execute(self, statement):
        return _ScopeResult((self.workspace_id, self.kb_id))

    async def get(self, model, object_id):
        if model is Workspace:
            return SimpleNamespace(id=object_id)
        return None


class _TargetSession:
    def __init__(self, workspace, knowledge_base, target) -> None:
        self.workspace = workspace
        self.knowledge_base = knowledge_base
        self.target = target

    async def get(self, model, object_id):
        if model is Workspace:
            return self.workspace
        if model is KnowledgeBase:
            return self.knowledge_base
        if model is User:
            return self.target
        return None


class DemoAccessBoundaryTest(unittest.IsolatedAsyncioTestCase):
    async def test_demo_accessible_ids_only_return_the_canonical_kb(self) -> None:
        workspace_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=True)

        result = await accessible_kb_ids(user, _ScopeSession(workspace_id, kb_id))

        self.assertEqual([kb_id], result)

    async def test_demo_read_operation_accepts_default_permission_levels(self) -> None:
        workspace_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=True)

        await require_kb_permission(kb_id, user, _ScopeSession(workspace_id, kb_id))

    async def test_demo_write_and_noncanonical_reads_are_denied(self) -> None:
        workspace_id = uuid.uuid4()
        canonical_kb_id = uuid.uuid4()
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=True)
        db = _ScopeSession(workspace_id, canonical_kb_id)

        with self.assertRaises(HTTPException) as write_error:
            await require_kb_permission(
                canonical_kb_id, user, db, levels=("write", "owner")
            )
        with self.assertRaises(HTTPException) as scope_error:
            await require_kb_permission(uuid.uuid4(), user, db)

        self.assertEqual("demo_read_only", write_error.exception.detail["code"])
        self.assertEqual(
            "knowledge_base_access_denied", scope_error.exception.detail["code"]
        )

    async def test_demo_workspace_access_is_limited_to_the_canonical_workspace(self) -> None:
        workspace_id = uuid.uuid4()
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=True)
        db = _ScopeSession(workspace_id, uuid.uuid4())

        await _require_workspace_access(workspace_id, user, db)
        with self.assertRaises(HTTPException) as raised:
            await _require_workspace_access(uuid.uuid4(), user, db)

        self.assertEqual("workspace_access_denied", raised.exception.detail["code"])

    async def test_admin_cannot_add_demo_user_to_another_workspace(self) -> None:
        workspace_id = uuid.uuid4()
        target = SimpleNamespace(id=uuid.uuid4(), is_demo=True)
        db = _TargetSession(
            SimpleNamespace(id=workspace_id, owner_id=uuid.uuid4()),
            None,
            target,
        )

        with self.assertRaises(HTTPException) as raised:
            await upsert_member(
                workspace_id,
                WorkspaceMemberUpsert(user_id=target.id, role="viewer"),
                user=SimpleNamespace(id=uuid.uuid4(), role="admin", is_demo=False),
                db=db,
            )

        self.assertEqual("demo_capability_denied", raised.exception.detail["code"])

    async def test_admin_cannot_grant_other_kb_permissions_to_demo_user(self) -> None:
        workspace_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        target = SimpleNamespace(id=uuid.uuid4(), is_demo=True)
        db = _TargetSession(
            None,
            SimpleNamespace(id=kb_id, workspace_id=workspace_id),
            target,
        )

        with self.assertRaises(HTTPException) as raised:
            await grant_permission(
                kb_id,
                PermissionGrant(user_id=target.id, level="read"),
                user=SimpleNamespace(id=uuid.uuid4(), role="admin", is_demo=False),
                db=db,
            )

        self.assertEqual("demo_capability_denied", raised.exception.detail["code"])

    async def test_admin_cannot_delete_demo_knowledge_base(self) -> None:
        demo_kb = SimpleNamespace(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            slug="demo-vpn",
            name="企业 IT 自助知识库",
        )
        db = SimpleNamespace(get=AsyncMock(return_value=demo_kb))
        with patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()):
            with self.assertRaises(HTTPException) as raised:
                await delete_kb(
                    demo_kb.id,
                    user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
                    db=db,
                )
        # 409 CONFLICT 而不是删除：demo KB 由系统维护，禁止页面上删除。
        self.assertEqual(409, raised.exception.status_code)

    async def test_admin_cannot_modify_demo_knowledge_base(self) -> None:
        from app.api.v1.knowledge_bases import update_kb
        from app.schemas.knowledge_base import KnowledgeBaseUpdate

        demo_kb = SimpleNamespace(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            slug="demo-vpn",
            name="企业 IT 自助知识库",
        )
        db = SimpleNamespace(get=AsyncMock(return_value=demo_kb))
        with patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()):
            with self.assertRaises(HTTPException) as raised:
                await update_kb(
                    demo_kb.id,
                    KnowledgeBaseUpdate(name="改名"),
                    user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
                    db=db,
                )
        self.assertEqual(409, raised.exception.status_code)


if __name__ == "__main__":
    unittest.main()
