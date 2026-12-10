import unittest

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import engine, isolated_read_session


class DatabaseBoundaryTest(unittest.IsolatedAsyncioTestCase):
    async def test_provider_reads_use_an_independent_session(self) -> None:
        async with AsyncSession(bind=engine, expire_on_commit=False) as db:
            async with isolated_read_session(db) as read_db:
                self.assertIsNot(read_db, db)
                self.assertIs(read_db.bind, db.bind)
                self.assertFalse(read_db.sync_session.new)

    async def test_provider_reads_reject_an_active_caller_transaction(self) -> None:
        async with AsyncSession(bind=engine, expire_on_commit=False) as db:
            await db.begin()

            with self.assertRaisesRegex(
                RuntimeError,
                "isolated_read_session_requires_inactive_transaction",
            ):
                async with isolated_read_session(db):
                    self.fail("active caller transaction must be rejected")

            self.assertTrue(db.in_transaction())


if __name__ == "__main__":
    unittest.main()
