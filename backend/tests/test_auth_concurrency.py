"""Password work must allow event-loop progress without occupying the DB pool."""

import asyncio
import os
import threading
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.auth import login
from app.models.user import User


DATABASE_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "")


@unittest.skipUnless(DATABASE_URL, "TEST_POSTGRES_DATABASE_URL is not configured")
class AuthConcurrencyTest(unittest.IsolatedAsyncioTestCase):
    async def test_password_check_allows_database_and_event_loop_progress(self) -> None:
        if "test" not in (make_url(DATABASE_URL).database or "").casefold():
            self.skipTest("requires a disposable test database")
        engine = create_async_engine(DATABASE_URL, pool_size=1, max_overflow=0, pool_timeout=0.2)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.addAsyncCleanup(engine.dispose)
        user = User(
            email=f"auth-pool-{uuid.uuid4()}@example.com", hashed_password="fixture", is_active=True
        )
        async with sessions() as db:
            db.add(user)
            await db.commit()

        started = threading.Event()
        progress = threading.Event()
        observed_progress: list[bool] = []

        def verify(*args):
            started.set()
            observed_progress.append(progress.wait(timeout=0.5))
            return True

        async def probe():
            while not started.is_set():
                await asyncio.sleep(0)
            async with sessions() as db:
                self.assertEqual(1, await db.scalar(text("SELECT 1")))
            progress.set()

        async def redis_success(**kwargs):
            async with sessions() as db:
                self.assertEqual(1, await db.scalar(text("SELECT 1")))

        with (
            patch("app.api.v1.auth.check_login_allowed", new=AsyncMock(return_value=0)),
            patch("app.api.v1.auth.record_login_success", new=redis_success),
            patch("app.api.v1.auth.verify_password", new=verify),
        ):
            probe_task = asyncio.create_task(probe())
            try:
                async with sessions() as db:
                    token = await login(
                        OAuth2PasswordRequestForm(username=user.email, password="fixture-password"),
                        db=db,
                    )
                self.assertTrue(token.access_token)
                await probe_task
            finally:
                progress.set()
                await asyncio.gather(probe_task, return_exceptions=True)
        self.assertEqual([True], observed_progress)
        self.assertEqual(0, engine.pool.checkedout())

        async def redis_failure(**kwargs):
            async with sessions() as db:
                self.assertEqual(1, await db.scalar(text("SELECT 1")))
            return 0

        with (
            patch("app.api.v1.auth.check_login_allowed", new=AsyncMock(return_value=0)),
            patch("app.api.v1.auth.record_login_failure", new=redis_failure),
            patch("app.api.v1.auth.verify_password", return_value=False),
        ):
            async with sessions() as db:
                with self.assertRaises(HTTPException) as caught:
                    await login(
                        OAuth2PasswordRequestForm(username=user.email, password="wrong-fixture"),
                        db=db,
                    )
            self.assertEqual(401, caught.exception.status_code)
        self.assertEqual(0, engine.pool.checkedout())
