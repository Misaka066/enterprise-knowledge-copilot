import unittest
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.model_cost import UserCostBucket
from app.observability.budget import (
    UserBudgetExceededError,
    UserBudgetOverdraftExceededError,
    _carry_in_debt,
    _expire_locked_bucket,
    get_user_budget_snapshot,
    preflight_user_budget,
)


class _SnapshotSession:
    def __init__(self, bucket=None) -> None:
        self.bucket = bucket

    async def get(self, model, identity):
        assert model is UserCostBucket
        return self.bucket


class _DebtSession:
    def __init__(self, previous) -> None:
        self.previous = previous

    async def scalar(self, statement):
        return self.previous


class _ExpirySession:
    def __init__(self, entries) -> None:
        self.entries = entries

    async def scalars(self, statement):
        return self.entries


def _bucket(
    *,
    spent: str = "0",
    reserved: str = "0",
    limit: str = "5",
    debt: str = "0",
):
    return SimpleNamespace(
        spent_cost=Decimal(spent),
        reserved_cost=Decimal(reserved),
        limit_snapshot=Decimal(limit),
        carry_in_debt=Decimal(debt),
    )


class UserBudgetTest(unittest.IsolatedAsyncioTestCase):
    async def test_preflight_releases_owned_transaction_before_returning(self) -> None:
        events: list[str] = []

        class OwnedSession:
            async def __aenter__(self):
                events.append("session_enter")
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                events.append("session_exit")

            def begin(self):
                session = self

                class Transaction:
                    async def __aenter__(self):
                        events.append("transaction_enter")
                        return session

                    async def __aexit__(self, exc_type, exc, traceback):
                        events.append("transaction_exit")

                return Transaction()

        request_db = AsyncSession()
        now = datetime(2026, 9, 6, tzinfo=timezone.utc)
        with (
            patch(
                "app.observability.budget.expire_stale_reservations",
                new=AsyncMock(),
            ) as expire,
            patch(
                "app.observability.budget._user_budget_limit",
                new=AsyncMock(return_value=Decimal("5")),
            ),
            patch(
                "app.observability.budget._lock_user_bucket",
                new=AsyncMock(return_value=_bucket()),
            ),
        ):
            await preflight_user_budget(
                request_db,
                uuid.uuid4(),
                now=now,
                session_factory=OwnedSession,
            )
        await request_db.close()
        expire.assert_awaited_once_with(now=now, session_factory=OwnedSession)

        self.assertEqual(
            [
                "session_enter",
                "transaction_enter",
                "transaction_exit",
                "session_exit",
            ],
            events,
        )

    async def test_snapshot_warns_at_eighty_percent_and_uses_daily_limit_snapshot(self) -> None:
        user_id = uuid.uuid4()
        now = datetime(2026, 7, 10, 7, tzinfo=timezone.utc)
        db = _SnapshotSession(_bucket(spent="4", limit="5"))

        with patch(
            "app.observability.budget._user_budget_limit",
            new=AsyncMock(return_value=Decimal("99")),
        ):
            snapshot = await get_user_budget_snapshot(db, user_id, now=now)

        self.assertEqual(5.0, snapshot["limit"])
        self.assertEqual(1.0, snapshot["remaining"])
        self.assertEqual(0.8, snapshot["ratio"])
        self.assertEqual("warning", snapshot["state"])

    async def test_snapshot_is_exhausted_at_one_hundred_percent(self) -> None:
        user_id = uuid.uuid4()
        db = _SnapshotSession(_bucket(spent="5", limit="5"))

        with patch(
            "app.observability.budget._user_budget_limit",
            new=AsyncMock(return_value=Decimal("5")),
        ):
            snapshot = await get_user_budget_snapshot(
                db, user_id, now=datetime(2026, 7, 10, tzinfo=timezone.utc)
            )

        self.assertEqual(0.0, snapshot["remaining"])
        self.assertEqual("exhausted", snapshot["state"])

    async def test_override_zero_pauses_new_work(self) -> None:
        user_id = uuid.uuid4()
        db = _SnapshotSession()
        paused_bucket = _bucket(limit="0")

        with (
            patch(
                "app.observability.budget._user_budget_limit",
                new=AsyncMock(return_value=Decimal("0")),
            ),
            patch(
                "app.observability.budget._lock_user_bucket",
                new=AsyncMock(return_value=paused_bucket),
            ),
        ):
            snapshot = await get_user_budget_snapshot(
                db, user_id, now=datetime(2026, 7, 10, tzinfo=timezone.utc)
            )
            with self.assertRaises(UserBudgetExceededError):
                await preflight_user_budget(
                    db, user_id, now=datetime(2026, 7, 10, tzinfo=timezone.utc)
                )

        self.assertEqual("paused", snapshot["state"])

    async def test_async_overdraft_stops_at_one_hundred_twenty_percent(self) -> None:
        user_id = uuid.uuid4()
        db = _SnapshotSession()
        at_hard_limit = _bucket(spent="6", limit="5")

        with (
            patch(
                "app.observability.budget._user_budget_limit",
                new=AsyncMock(return_value=Decimal("5")),
            ),
            patch(
                "app.observability.budget._lock_user_bucket",
                new=AsyncMock(return_value=at_hard_limit),
            ),
            patch.object(settings, "user_budget_overdraft_percent", 20.0),
        ):
            with self.assertRaises(UserBudgetOverdraftExceededError):
                await preflight_user_budget(
                    db,
                    user_id,
                    allow_overdraft=True,
                    now=datetime(2026, 7, 10, tzinfo=timezone.utc),
                )

    async def test_debt_rolls_forward_until_a_later_day_absorbs_it(self) -> None:
        user_id = uuid.uuid4()
        previous = _bucket(spent="5", reserved="0", limit="5", debt="1")

        debt = await _carry_in_debt(_DebtSession(previous), user_id, date(2026, 7, 11))

        self.assertEqual(Decimal("1"), debt)

    async def test_unsettled_prior_day_reservation_is_carried_conservatively(self) -> None:
        user_id = uuid.uuid4()
        previous = _bucket(spent="5", reserved="1", limit="5", debt="0")

        debt = await _carry_in_debt(_DebtSession(previous), user_id, date(2026, 7, 11))

        self.assertEqual(Decimal("1"), debt)

    async def test_expired_reservation_moves_user_cost_from_reserved_to_spent(self) -> None:
        user_id = uuid.uuid4()
        budget_date = date(2026, 7, 10)
        entry = SimpleNamespace(
            reserved_cost=Decimal("1"),
            workspace_id=None,
            user_id=user_id,
            actual_cost=Decimal("0"),
            status="reserved",
            settled_at=None,
            charge_reason=None,
        )
        global_bucket = SimpleNamespace(
            budget_date=budget_date,
            reserved_cost=Decimal("1"),
            spent_cost=Decimal("0"),
        )
        user_bucket = _bucket(reserved="1", limit="5")

        with (
            patch(
                "app.observability.budget._user_budget_limit",
                new=AsyncMock(return_value=Decimal("5")),
            ),
            patch(
                "app.observability.budget._lock_user_bucket",
                new=AsyncMock(return_value=user_bucket),
            ),
        ):
            await _expire_locked_bucket(
                _ExpirySession([entry]),
                global_bucket,
                datetime(2026, 7, 10, tzinfo=timezone.utc),
            )

        self.assertEqual(Decimal("0"), user_bucket.reserved_cost)
        self.assertEqual(Decimal("1"), user_bucket.spent_cost)
        self.assertEqual("charged", entry.status)
        self.assertEqual("reservation_expired", entry.charge_reason)

    async def test_beijing_day_and_reset_time_are_exposed_to_the_client(self) -> None:
        user_id = uuid.uuid4()
        now = datetime(2026, 7, 9, 16, 0, tzinfo=timezone.utc)
        db = _SnapshotSession()

        with patch(
            "app.observability.budget._user_budget_limit",
            new=AsyncMock(return_value=Decimal("5")),
        ):
            snapshot = await get_user_budget_snapshot(db, user_id, now=now)

        self.assertEqual("2026-07-10", snapshot["budget_date"])
        self.assertEqual("2026-07-11T00:00:00+08:00", snapshot["reset_at"].isoformat())
