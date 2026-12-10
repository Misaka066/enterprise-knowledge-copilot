import unittest
from unittest.mock import AsyncMock, patch

from app.services import login_guard


class _BoomRedis:
    async def ttl(self, key):
        raise ConnectionError("redis down")

    async def incr(self, key):
        raise ConnectionError("redis down")

    async def expire(self, key, seconds):
        raise ConnectionError("redis down")

    async def set(self, key, value, ex=None):
        raise ConnectionError("redis down")

    async def delete(self, *keys):
        raise ConnectionError("redis down")

    async def aclose(self):
        return None


class LoginGuardDegradeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        login_guard._local.clear()

    async def test_redis_failure_falls_back_to_local_limiter(self) -> None:
        with (
            patch.object(login_guard.settings, "debug", False),
            patch.object(login_guard.settings, "login_rate_account_limit", 3),
            patch.object(login_guard.settings, "login_rate_ip_limit", 20),
            patch.object(login_guard.settings, "login_rate_window_seconds", 300),
            patch.object(login_guard.settings, "login_lock_seconds", 300),
            patch(
                "app.services.login_guard._redis",
                new=AsyncMock(return_value=_BoomRedis()),
            ),
        ):
            for _ in range(2):
                retry = await login_guard.record_login_failure(
                    email="user@example.com",
                    client_ip="1.1.1.1",
                )
                self.assertEqual(0, retry)
            blocked = await login_guard.record_login_failure(
                email="user@example.com",
                client_ip="1.1.1.1",
            )
            self.assertGreaterEqual(blocked, 1)
            still_blocked = await login_guard.check_login_allowed(
                email="user@example.com",
                client_ip="1.1.1.1",
            )
            self.assertGreaterEqual(still_blocked, 1)


if __name__ == "__main__":
    unittest.main()
