import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.models.user import User
from scripts import seed_admin


class _SeedSession:
    def __init__(self, existing: User | None = None):
        self.existing = existing
        self.added: list[User] = []
        self.scalar_calls = 0
        self.commit_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def scalar(self, statement):
        self.scalar_calls += 1
        return self.existing

    def add(self, user: User):
        self.added.append(user)
        self.existing = user

    async def commit(self):
        self.commit_calls += 1


class SeedAdminTest(unittest.IsolatedAsyncioTestCase):
    async def _run_seed(
        self,
        session: _SeedSession,
        *,
        email: str,
        password: str,
        debug: bool,
    ) -> None:
        fake_engine = SimpleNamespace(dispose=AsyncMock())
        env = {"ADMIN_EMAIL": email, "ADMIN_PASSWORD": password}
        with (
            patch.dict(seed_admin.os.environ, env, clear=True),
            patch.object(seed_admin.settings, "debug", debug),
            patch.object(seed_admin, "SessionLocal", return_value=session),
            patch.object(seed_admin, "engine", fake_engine),
        ):
            await seed_admin.main()

    async def test_existing_admin_with_legacy_weak_password_is_untouched(self) -> None:
        existing = User(
            email="ops@example.com",
            hashed_password="legacy-hash",
            display_name="Admin",
            role="admin",
        )
        session = _SeedSession(existing)

        with (
            patch.object(seed_admin, "validate_new_password") as validate_password,
            patch.object(seed_admin, "hash_password") as hash_password,
        ):
            await self._run_seed(
                session,
                email="ops@example.com",
                password="short",
                debug=False,
            )

        validate_password.assert_not_called()
        hash_password.assert_not_called()
        self.assertEqual(0, session.commit_calls)
        self.assertEqual([], session.added)

    async def test_production_rejects_empty_credentials_before_query(self) -> None:
        for email, password in (("", "strong-password"), ("ops@example.com", "")):
            with self.subTest(email=email, password=password):
                session = _SeedSession()
                with self.assertRaises(RuntimeError):
                    await self._run_seed(
                        session,
                        email=email,
                        password=password,
                        debug=False,
                    )
                self.assertEqual(0, session.scalar_calls)

    async def test_empty_database_rejects_weak_password(self) -> None:
        session = _SeedSession()

        with self.assertRaises(RuntimeError):
            await self._run_seed(
                session,
                email="ops@example.com",
                password="short",
                debug=False,
            )

        self.assertEqual(1, session.scalar_calls)
        self.assertEqual(0, session.commit_calls)
        self.assertEqual([], session.added)

    async def test_empty_database_creates_admin_with_safe_password(self) -> None:
        session = _SeedSession()

        with patch.object(seed_admin, "hash_password", return_value="hashed") as hash_password:
            await self._run_seed(
                session,
                email="ops@example.com",
                password="strong-password",
                debug=False,
            )

        hash_password.assert_called_once_with("strong-password")
        self.assertEqual(1, session.commit_calls)
        self.assertEqual(1, len(session.added))
        self.assertEqual("ops@example.com", session.added[0].email)
        self.assertEqual("hashed", session.added[0].hashed_password)

    async def test_repeated_seed_only_creates_and_commits_once(self) -> None:
        session = _SeedSession()

        with (
            patch.object(
                seed_admin,
                "validate_new_password",
                wraps=seed_admin.validate_new_password,
            ) as validate_password,
            patch.object(seed_admin, "hash_password", return_value="hashed") as hash_password,
        ):
            await self._run_seed(
                session,
                email="admin@example.com",
                password="strong-password",
                debug=True,
            )
            await self._run_seed(
                session,
                email="admin@example.com",
                password="strong-password",
                debug=True,
            )

        validate_password.assert_called_once_with("strong-password")
        hash_password.assert_called_once_with("strong-password")
        self.assertEqual(1, session.commit_calls)
        self.assertEqual(1, len(session.added))


if __name__ == "__main__":
    unittest.main()
