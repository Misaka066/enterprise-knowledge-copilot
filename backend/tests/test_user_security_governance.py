import unittest
import uuid
from types import SimpleNamespace

import jwt as pyjwt
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.v1.auth import login
from app.api.v1.users import create_user, deactivate_user, reset_password, update_user
from app.config import settings
from app.db import get_db
from app.deps import get_current_user, require_admin
from app.models.audit import AuditLog
from app.models.user import User
from app.schemas.user import PasswordReset, UserCreate, UserUpdate
from app.security import create_access_token, verify_password


class UserSession:
    def __init__(self, *, target: User | None = None, scalar_results=None) -> None:
        self.target = target
        self.scalar_results = list(scalar_results or [])
        self.added: list[object] = []
        self.executed: list[object] = []
        self.commits = 0

    async def get(self, model, object_id):
        return self.target

    async def scalar(self, statement):
        return self.scalar_results.pop(0) if self.scalar_results else None

    async def execute(self, statement):
        self.executed.append(statement)

    def add(self, item: object) -> None:
        self.added.append(item)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, item: object) -> None:
        return None


def target_user(*, role: str = "user", active: bool = True) -> User:
    return User(
        id=uuid.uuid4(),
        email="target@example.com",
        display_name="Target",
        hashed_password="unused",
        role=role,
        is_active=active,
        token_version=0,
    )


class UserSecurityGovernanceTest(unittest.IsolatedAsyncioTestCase):
    async def test_user_creation_is_audited_without_password(self) -> None:
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
        db = UserSession()
        raw_password = "correct-horse-2026"

        created = await create_user(
            UserCreate(
                email="new@example.com",
                password=raw_password,
                display_name="New User",
                role="user",
            ),
            user=actor,
            db=db,
        )

        audit = next(item for item in db.added if isinstance(item, AuditLog))
        self.assertEqual("user.created", audit.action)
        self.assertNotIn("password", str(audit.details).lower())
        self.assertNotIn(raw_password, str(audit.details))
        self.assertTrue(verify_password(raw_password, created.hashed_password))
        self.assertEqual(1, db.commits)

    async def test_user_email_is_stored_casefolded_so_login_can_find_it(self) -> None:
        # Observed on the real stack: a user created as Reader-2026T@example.com
        # could never log in because login casefolds the username.
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
        db = UserSession()

        created = await create_user(
            UserCreate(email="Reader-2026T@Example.com", password="correct-horse-2026", role="user"),
            user=actor,
            db=db,
        )

        self.assertEqual("reader-2026t@example.com", created.email)

    async def test_role_change_is_audited_with_old_and_new_role(self) -> None:
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
        target = target_user(role="admin")
        db = UserSession(target=target, scalar_results=[2])

        await update_user(
            target.id,
            UserUpdate(role="user"),
            user=actor,
            db=db,
        )

        audit = next(item for item in db.added if isinstance(item, AuditLog))
        self.assertEqual("user.role_changed", audit.action)
        self.assertEqual("admin", audit.details["old_role"])
        self.assertEqual("user", audit.details["new_role"])
        # finding-03: admin 降为 user 时吊销已签发 token。
        self.assertTrue(audit.details["token_revoked"])
        # REV-101: token_version 在 DB 端原子自增（与 reset_password 一致），
        # 不再在 Python 对象上 +1。断言执行了 update 语句而非检查内存值。
        self.assertEqual(1, len(db.executed))
        update_sql = str(
            db.executed[0].compile(compile_kwargs={"literal_binds": True})
        )
        self.assertIn("token_version=(users.token_version + 1)".replace(" ", ""), update_sql.replace(" ", ""))

    def test_user_update_rejects_security_sensitive_fields(self) -> None:
        # finding-11: UserUpdate must refuse is_demo / token_version mass-assignment.
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            UserUpdate(is_demo=True)
        with self.assertRaises(ValidationError):
            UserUpdate(token_version=99)

    async def test_user_update_role_null_does_not_corrupt_target(self) -> None:
        """REV-102: payload {"role": null} 不得把 None 赋给 NOT NULL 列导致 500。

        allowlist 写 role 时必须排除 None（与校验分支对齐），role=null 被静默忽略，
        target.role 保持原值。
        """
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
        target = target_user(role="admin")
        db = UserSession(target=target, scalar_results=[2])

        await update_user(
            target.id,
            UserUpdate(role=None),
            user=actor,
            db=db,
        )

        # role=None 被忽略，target.role 保持 admin（不变更）。
        self.assertEqual("admin", target.role)

    async def test_role_downgrade_revokes_previously_issued_tokens(self) -> None:
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
        target = target_user(role="admin")
        db = UserSession(target=target, scalar_results=[2])
        old_token = create_access_token(str(target.id), target.token_version)

        await update_user(
            target.id,
            UserUpdate(role="user"),
            user=actor,
            db=db,
        )

        # REV-101: token_version 在 DB 端原子自增；模拟刷新后的状态验证旧 token 失效。
        self.assertEqual(1, len(db.executed))
        update_sql = str(
            db.executed[0].compile(compile_kwargs={"literal_binds": True})
        )
        self.assertIn("token_version=(users.token_version + 1)".replace(" ", ""), update_sql.replace(" ", ""))
        target.token_version = 1
        with self.assertRaises(HTTPException) as revoked:
            await get_current_user(token=old_token, db=db)
        self.assertEqual(401, revoked.exception.status_code)
        self.assertEqual("invalid_credentials", revoked.exception.detail["code"])

    async def test_password_reset_audit_never_contains_password(self) -> None:
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
        target = target_user()
        db = UserSession(target=target)
        raw_password = "another-passphrase-2026"

        await reset_password(
            target.id,
            PasswordReset(password=raw_password),
            user=actor,
            db=db,
        )

        audit = next(item for item in db.added if isinstance(item, AuditLog))
        self.assertEqual("user.password_reset", audit.action)
        self.assertEqual({"sessions_revoked": True}, audit.details)
        self.assertNotIn(raw_password, str(audit.details))

    async def test_password_reset_revokes_previously_issued_tokens(self) -> None:
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
        target = target_user()
        old_token = create_access_token(str(target.id), target.token_version)

        resolved = await get_current_user(token=old_token, db=UserSession(target=target))
        self.assertIs(target, resolved)

        reset_db = UserSession(target=target)
        await reset_password(
            target.id,
            PasswordReset(password="fresh-passphrase-2026"),
            user=actor,
            db=reset_db,
        )
        # 自增必须发生在数据库端（token_version = token_version + 1），
        # 并发重置才不会互相覆盖。
        self.assertEqual(1, len(reset_db.executed))
        update_sql = str(
            reset_db.executed[0].compile(compile_kwargs={"literal_binds": True})
        )
        self.assertIn("token_version=(users.token_version + 1)".replace(" ", ""), update_sql.replace(" ", ""))

        target.token_version = 1
        with self.assertRaises(HTTPException) as revoked:
            await get_current_user(token=old_token, db=UserSession(target=target))
        self.assertEqual(401, revoked.exception.status_code)
        self.assertEqual("invalid_credentials", revoked.exception.detail["code"])

        new_token = create_access_token(str(target.id), target.token_version)
        self.assertIs(target, await get_current_user(token=new_token, db=UserSession(target=target)))

    async def test_legacy_token_without_required_claims_is_rejected(self) -> None:
        target = target_user()
        legacy_token = pyjwt.encode(
            {"sub": str(target.id)},
            settings.jwt_secret,
            algorithm=settings.jwt_algorithm,
        )

        with self.assertRaises(HTTPException) as revoked:
            await get_current_user(token=legacy_token, db=UserSession(target=target))
        self.assertEqual(401, revoked.exception.status_code)
        self.assertEqual("invalid_credentials", revoked.exception.detail["code"])

    async def test_current_user_dependency_accepts_access_cookie(self) -> None:
        target = target_user()
        token = create_access_token(str(target.id), target.token_version)
        protected = FastAPI()

        async def override_db():
            yield UserSession(target=target)

        @protected.get("/protected")
        async def protected_route(user: User = Depends(get_current_user)):
            return {"user_id": str(user.id)}

        protected.dependency_overrides[get_db] = override_db
        with TestClient(protected) as client:
            client.cookies.set(settings.auth_cookie_name, token)
            response = client.get("/protected")

        self.assertEqual(200, response.status_code)
        self.assertEqual(str(target.id), response.json()["user_id"])

    async def test_bearer_token_wins_over_stale_access_cookie(self) -> None:
        bearer_user = target_user()
        cookie_user = target_user()
        cookie_user.id = uuid.uuid4()
        cookie_user.email = "cookie@example.com"
        users = {bearer_user.id: bearer_user, cookie_user.id: cookie_user}

        class MultiUserSession(UserSession):
            async def get(self, model, object_id):
                return users.get(object_id)

        bearer = create_access_token(str(bearer_user.id), bearer_user.token_version)
        stale_cookie = create_access_token(str(cookie_user.id), cookie_user.token_version)
        protected = FastAPI()

        async def override_db():
            yield MultiUserSession()

        @protected.get("/protected")
        async def protected_route(user: User = Depends(get_current_user)):
            return {"user_id": str(user.id)}

        protected.dependency_overrides[get_db] = override_db
        with TestClient(protected) as client:
            client.cookies.set(settings.auth_cookie_name, stale_cookie)
            response = client.get(
                "/protected",
                headers={"Authorization": f"Bearer {bearer}"},
            )

        self.assertEqual(200, response.status_code)
        self.assertEqual(str(bearer_user.id), response.json()["user_id"])

    async def test_invalid_bearer_does_not_fall_back_to_cookie(self) -> None:
        cookie_user = target_user()
        valid_cookie = create_access_token(str(cookie_user.id), cookie_user.token_version)
        missing_user_id = uuid.uuid4()
        bad_bearer = create_access_token(str(missing_user_id), 0)
        protected = FastAPI()

        class StrictSession(UserSession):
            async def get(self, model, object_id):
                if object_id == cookie_user.id:
                    return cookie_user
                return None

        async def override_db():
            yield StrictSession(target=cookie_user)

        @protected.get("/protected")
        async def protected_route(user: User = Depends(get_current_user)):
            return {"user_id": str(user.id)}

        protected.dependency_overrides[get_db] = override_db
        with TestClient(protected) as client:
            client.cookies.set(settings.auth_cookie_name, valid_cookie)
            response = client.get(
                "/protected",
                headers={"Authorization": f"Bearer {bad_bearer}"},
            )

        self.assertEqual(401, response.status_code)

    async def test_deactivation_is_audited(self) -> None:
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
        target = target_user()
        db = UserSession(target=target)

        await deactivate_user(target.id, user=actor, db=db)

        audit = next(item for item in db.added if isinstance(item, AuditLog))
        self.assertEqual("user.deactivated", audit.action)
        self.assertFalse(target.is_active)
        # REV-101: 停用时 token_version 在 DB 端原子自增（与 reset_password 一致）。
        self.assertEqual(1, len(db.executed))
        update_sql = str(
            db.executed[0].compile(compile_kwargs={"literal_binds": True})
        )
        self.assertIn("token_version=(users.token_version + 1)".replace(" ", ""), update_sql.replace(" ", ""))

    async def test_auth_and_admin_errors_use_stable_chinese_contract(self) -> None:
        with self.assertRaises(HTTPException) as login_error:
            await login(
                SimpleNamespace(username="missing@example.com", password="irrelevant"),
                db=UserSession(),
            )
        self.assertEqual("invalid_credentials", login_error.exception.detail["code"])
        self.assertEqual("邮箱或密码错误。", login_error.exception.detail["message"])

        with self.assertRaises(HTTPException) as admin_error:
            await require_admin(SimpleNamespace(role="user"))
        self.assertEqual("admin_required", admin_error.exception.detail["code"])
        self.assertTrue(admin_error.exception.detail["message"].endswith("。"))


if __name__ == "__main__":
    unittest.main()
