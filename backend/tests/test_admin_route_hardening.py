"""路由级回归测试:防止两类“函数存在但行为/注册有缺陷”的回归。

与 tests/test_review_hardening.py 直接调函数不同,这里走真实 HTTP 层
(挂载后的 FastAPI app + TestClient),因此能捕获:
  - revoke_permission 缺 @router.delete 装饰器导致的 404(路由未注册);
  - update_user / deactivate_user 把最后一个启用中的 admin 降权/停用导致的锁死。

数据库用假 session(不连真库);当前用户用 admin 覆盖
(admin 会让 require_kb_permission 直接短路,无需真实权限数据)。
"""
import unittest
import uuid
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.db import get_db
from app.deps import get_current_user
from app.main import app
from app.models.permission import Permission
from app.models.user import User


class FakeSession:
    """最小可控的 async session 替身,按需返回 get/scalar 结果并记录写操作。"""

    def __init__(self, *, get_result=None, scalar_results=None):
        self._get_result = get_result
        self._scalars = list(scalar_results or [])
        self.deleted: list = []
        self.added: list = []
        self.commits = 0
        self.refreshed: list = []

    async def get(self, model, object_id):
        return self._get_result

    async def scalar(self, statement):
        return self._scalars.pop(0) if self._scalars else None

    async def scalars(self, statement):
        return []

    async def execute(self, statement):
        return SimpleNamespace(all=lambda: [])

    async def delete(self, item):
        self.deleted.append(item)

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1

    async def refresh(self, item):
        self.refreshed.append(item)


class AdminRouteHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)
        # admin 当前用户:满足 require_admin,并让 require_kb_permission 短路。
        self._admin = SimpleNamespace(id=uuid.uuid4(), role="admin", is_active=True)
        app.dependency_overrides[get_current_user] = lambda: self._admin

    def tearDown(self) -> None:
        app.dependency_overrides.clear()

    def _use_db(self, session: FakeSession) -> None:
        async def _get_db():
            yield session

        app.dependency_overrides[get_db] = _get_db

    # ---- P1: DELETE /permissions/{user_id} 路由注册 -------------------------

    def test_revoke_permission_route_is_registered(self) -> None:
        """通过公开 OpenAPI 契约验证 DELETE 已注册，不依赖 FastAPI 内部路由结构。"""
        path = app.openapi()["paths"].get(
            "/api/v1/knowledge-bases/{kb_id}/permissions/{user_id}"
        )

        self.assertIsNotNone(path, "permissions path not registered")
        self.assertIn("delete", path, "DELETE permissions route not registered")

    def test_revoke_permission_returns_204(self) -> None:
        kb_id = uuid.uuid4()
        user_id = uuid.uuid4()
        permission = Permission(
            id=uuid.uuid4(), user_id=user_id, knowledge_base_id=kb_id, level="read"
        )
        # scalar 调用顺序:① 查权限 → permission;② owner 计数 → 5。
        session = FakeSession(scalar_results=[permission, 5])
        self._use_db(session)

        resp = self.client.delete(
            f"/api/v1/knowledge-bases/{kb_id}/permissions/{user_id}"
        )

        # 修复前路由未注册 → 404;修复后正确删除 → 204。
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(session.deleted, [permission])
        self.assertEqual(session.commits, 1)

    def test_revoke_last_owner_is_rejected(self) -> None:
        kb_id = uuid.uuid4()
        user_id = uuid.uuid4()
        permission = Permission(
            id=uuid.uuid4(), user_id=user_id, knowledge_base_id=kb_id, level="owner"
        )
        session = FakeSession(scalar_results=[permission, 1])  # owner 计数 = 1
        self._use_db(session)

        resp = self.client.delete(
            f"/api/v1/knowledge-bases/{kb_id}/permissions/{user_id}"
        )

        self.assertEqual(resp.status_code, 400)
        self.assertEqual("last_owner_required", resp.json()["detail"]["code"])
        self.assertEqual(session.deleted, [])

    # ---- P2: 最后一个启用中的 admin 不可降权/停用 --------------------------

    def _admin_target(self) -> User:
        return User(
            id=uuid.uuid4(),
            email="admin@example.com",
            display_name="Admin",
            role="admin",
            is_active=True,
        )

    def test_demote_last_active_admin_via_patch_is_rejected(self) -> None:
        target = self._admin_target()
        session = FakeSession(get_result=target, scalar_results=[1])  # 启用中 admin = 1
        self._use_db(session)

        resp = self.client.patch(
            f"/api/v1/users/{target.id}", json={"role": "user"}
        )

        self.assertEqual(resp.status_code, 400)
        self.assertEqual("last_active_admin_required", resp.json()["detail"]["code"])
        self.assertEqual(session.commits, 0)
        self.assertEqual(target.role, "admin")  # 未被改写

    def test_demote_admin_allowed_when_another_admin_exists(self) -> None:
        target = self._admin_target()
        session = FakeSession(get_result=target, scalar_results=[2])  # 启用中 admin = 2
        self._use_db(session)

        resp = self.client.patch(
            f"/api/v1/users/{target.id}", json={"role": "user"}
        )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["role"], "user")
        self.assertEqual(session.commits, 1)

    def test_deactivate_last_active_admin_via_patch_body_is_rejected(self) -> None:
        target = self._admin_target()
        session = FakeSession(get_result=target, scalar_results=[1])
        self._use_db(session)

        resp = self.client.patch(
            f"/api/v1/users/{target.id}", json={"is_active": False}
        )

        self.assertEqual(resp.status_code, 400)
        self.assertEqual("last_active_admin_required", resp.json()["detail"]["code"])
        self.assertEqual(session.commits, 0)
        self.assertTrue(target.is_active)

    def test_deactivate_last_active_admin_endpoint_is_rejected(self) -> None:
        target = self._admin_target()
        session = FakeSession(get_result=target, scalar_results=[1])
        self._use_db(session)

        resp = self.client.patch(f"/api/v1/users/{target.id}/deactivate")

        self.assertEqual(resp.status_code, 400)
        self.assertEqual("last_active_admin_required", resp.json()["detail"]["code"])
        self.assertEqual(session.commits, 0)
        self.assertTrue(target.is_active)

    def test_deactivate_admin_allowed_when_another_admin_exists(self) -> None:
        target = self._admin_target()
        session = FakeSession(get_result=target, scalar_results=[2])
        self._use_db(session)

        resp = self.client.patch(f"/api/v1/users/{target.id}/deactivate")

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["is_active"])
        self.assertEqual(session.commits, 1)


if __name__ == "__main__":
    unittest.main()
