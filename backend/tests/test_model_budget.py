import unittest
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.api.v1.settings import update_settings_endpoint
from app.config import settings
from app.models.model_cost import ModelCostEntry
from app.models.setting import AppSetting
from app.observability.budget import (
    BudgetedEmbedding,
    BudgetedLLM,
    BudgetedOcr,
    BudgetedReranker,
    BudgetedVision,
    CostReservation,
    ModelPricingConfigurationError,
    ProviderCallAlreadySettled,
    ProviderCallIdentityConflict,
    budget_enabled,
    estimate_reserved_cost,
    expire_stale_reservations,
    get_budget_snapshot,
    output_token_cap,
    reserve_model_cost,
    resolve_model_prices,
    resolve_runtime_pricing,
    shanghai_budget_date,
)
from app.providers.base import LLMResult
from app.providers.registry import (
    get_embedder,
    get_llm,
    get_ocr_provider,
    get_reranker,
    get_vision_provider,
)
from app.providers.resilience import (
    ResilientEmbedding,
    ResilientLLM,
    ResilientOcr,
    ResilientReranker,
    ResilientVision,
)
from app.schemas.settings import SettingsUpdate
from app.services.settings_service import (
    _normalize,
    get_effective_settings,
    get_public_settings,
    update_settings,
)


def _settings(**overrides):
    values = {
        "max_daily_model_cost": 1.0,
        "llm_max_output_tokens": 2048,
        "llm_pricing_mode": "custom",
        "llm_input_cost_per_million": 1.0,
        "llm_output_cost_per_million": 2.0,
        "llm_provider": "openai",
        "llm_model": "custom-model",
    }
    values.update(overrides)
    return values


class FakeLLM:
    def __init__(self) -> None:
        self.generate_kwargs = None
        self.stream_kwargs = None

    async def generate(self, messages, **kwargs):
        self.generate_kwargs = kwargs
        return LLMResult(content="ok", token_in=10, token_out=5)

    async def stream(self, messages, **kwargs):
        self.stream_kwargs = kwargs
        yield "a"
        yield "b"


class SettingsSession:
    def __init__(self, row=None) -> None:
        self.row = row

    async def scalar(self, statement):
        return self.row

    async def scalars(self, statement):
        return []

    def add(self, item):
        self.row = item


class _AsyncContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class BudgetSession:
    def __init__(self, *, stale_dates=()) -> None:
        self.stale_dates = list(stale_dates)
        self.buckets = []
        self.added = []
        self.existing_entry = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def begin(self):
        return _AsyncContext()

    async def scalars(self, statement):
        return list(self.stale_dates)

    async def scalar(self, statement):
        descriptions = getattr(statement, "column_descriptions", [])
        if descriptions and descriptions[0].get("entity") is ModelCostEntry:
            return self.existing_entry
        return self.buckets.pop(0) if self.buckets else None

    def add(self, item):
        self.added.append(item)

    async def flush(self):
        for item in self.added:
            if getattr(item, "id", None) is None:
                item.id = uuid.uuid4()


class ModelBudgetTest(unittest.IsolatedAsyncioTestCase):
    def test_judge_reasoning_budget_preserves_explicit_and_configured_limits(self):
        runtime = {"llm_max_output_tokens": 4096, "eval_metric_max_output_tokens": 2048}
        self.assertEqual(2048, output_token_cap(runtime, "eval_metric", 2048))
        self.assertEqual(256, output_token_cap(runtime, "eval_metric", 256))
        self.assertEqual(512, output_token_cap({"llm_max_output_tokens": 4096}, "eval_metric"))
        self.assertEqual(512, output_token_cap(runtime, "query_rewrite"))
        self.assertEqual(1024, output_token_cap({**runtime, "llm_max_output_tokens": 1024}, "eval_metric"))

    def test_chat_output_cap_uses_workspace_configured_limit(self) -> None:
        self.assertEqual(
            4096,
            output_token_cap({"llm_max_output_tokens": 4096}, "chat"),
        )

    def test_generation_supports_quality_preset_with_hard_safety_ceiling(self) -> None:
        self.assertEqual(8192, output_token_cap({"llm_max_output_tokens": 8192}, "chat"))
        self.assertEqual(16384, output_token_cap({"llm_max_output_tokens": 50000}, "chat"))
        self.assertEqual(512, output_token_cap({"llm_max_output_tokens": 8192}, "query_rewrite"))

    async def test_global_stale_sweep_processes_all_budget_dates_in_order(self) -> None:
        old = date(2026, 7, 8)
        recent = date(2026, 7, 9)
        session = BudgetSession(stale_dates=[recent, old])
        session.buckets = [
            type("Bucket", (), {"budget_date": old})(),
            type("Bucket", (), {"budget_date": recent})(),
        ]
        expired = []

        with patch(
            "app.observability.budget._expire_locked_bucket",
            new=AsyncMock(side_effect=lambda db, bucket, now: expired.append(bucket.budget_date)),
        ):
            await expire_stale_reservations(
                now=datetime(2026, 7, 10, tzinfo=timezone.utc),
                session_factory=lambda: session,
            )

        self.assertEqual([old, recent], expired)

    async def test_reservation_runs_global_stale_sweep_before_locking_today(self) -> None:
        session = BudgetSession()
        bucket = type(
            "Bucket",
            (),
            {"spent_cost": Decimal("0"), "reserved_cost": Decimal("0")},
        )()
        events = []

        async def sweep(**kwargs):
            events.append(("sweep", kwargs.get("bucket_date")))

        async def lock_bucket(db, bucket_date):
            events.append(("lock", bucket_date))
            return bucket

        async def expire_bucket(db, locked_bucket, now):
            events.append(("expire", None))

        with (
            patch("app.observability.budget.expire_stale_reservations", new=sweep),
            patch("app.observability.budget._lock_bucket", new=lock_bucket),
            patch("app.observability.budget._expire_locked_bucket", new=expire_bucket),
        ):
            await reserve_model_cost(
                runtime_settings=_settings(),
                purpose="chat",
                provider="openai",
                model="custom-model",
                payload={"messages": []},
                max_output_tokens=1,
                now=datetime(2026, 7, 10, tzinfo=timezone.utc),
                session_factory=lambda: session,
            )

        self.assertEqual("sweep", events[0][0])
        self.assertIsNone(events[0][1])
        self.assertEqual("lock", events[1][0])

    async def test_reservation_persists_gateway_call_identity(self) -> None:
        session = BudgetSession()
        bucket = type(
            "Bucket",
            (),
            {"spent_cost": Decimal("0"), "reserved_cost": Decimal("0")},
        )()
        provider_call_id = uuid.uuid4()
        reservation_id = uuid.uuid4()

        with (
            patch(
                "app.observability.budget.expire_stale_reservations",
                new=AsyncMock(),
            ),
            patch(
                "app.observability.budget._expire_locked_bucket",
                new=AsyncMock(),
            ),
            patch(
                "app.observability.budget._lock_bucket",
                new=AsyncMock(return_value=bucket),
            ),
        ):
            reservation = await reserve_model_cost(
                runtime_settings=_settings(),
                purpose="chat",
                provider="openai",
                model="custom-model",
                payload={"messages": []},
                max_output_tokens=1,
                provider_call_id=provider_call_id,
                reservation_id=reservation_id,
                request_id="req-ledger",
                idempotency_key="turn-1:chat",
                session_factory=lambda: session,
            )

        entry = session.added[-1]
        self.assertEqual(provider_call_id, entry.provider_call_id)
        self.assertEqual(reservation_id, entry.reservation_id)
        self.assertEqual("req-ledger", entry.request_id)
        self.assertEqual("turn-1:chat", entry.idempotency_key)
        self.assertEqual(provider_call_id, reservation.provider_call_id)
        self.assertEqual(reservation_id, reservation.reservation_id)
        self.assertEqual(64, len(entry.request_fingerprint))
        self.assertEqual(entry.request_fingerprint, reservation.request_fingerprint)

    async def test_reservation_replay_reuses_same_entry_without_incrementing_bucket(self) -> None:
        session = BudgetSession()
        bucket = type(
            "Bucket",
            (),
            {"spent_cost": Decimal("0"), "reserved_cost": Decimal("0")},
        )()
        provider_call_id = uuid.uuid4()
        reservation_id = uuid.uuid4()

        async def reserve() -> CostReservation:
            with (
                patch(
                    "app.observability.budget.expire_stale_reservations",
                    new=AsyncMock(),
                ),
                patch(
                    "app.observability.budget._expire_locked_bucket",
                    new=AsyncMock(),
                ),
                patch(
                    "app.observability.budget._lock_bucket",
                    new=AsyncMock(return_value=bucket),
                ),
            ):
                return await reserve_model_cost(
                    runtime_settings=_settings(),
                    purpose="chat",
                    provider="openai",
                    model="custom-model",
                    payload={"messages": [{"role": "user", "content": "same"}]},
                    max_output_tokens=32,
                    provider_call_id=provider_call_id,
                    reservation_id=reservation_id,
                    session_factory=lambda: session,
                )

        first = await reserve()
        first_reserved = bucket.reserved_cost
        session.existing_entry = session.added[-1]
        replay = await reserve()

        self.assertEqual(first.entry_id, replay.entry_id)
        self.assertTrue(replay.replayed)
        self.assertEqual(first_reserved, bucket.reserved_cost)
        self.assertEqual(1, len(session.added))

        with self.assertRaises(ProviderCallIdentityConflict):
            with patch(
                "app.observability.budget.expire_stale_reservations",
                new=AsyncMock(),
            ):
                await reserve_model_cost(
                    runtime_settings=_settings(),
                    purpose="chat",
                    provider="openai",
                    model="custom-model",
                    payload={"messages": [{"role": "user", "content": "same"}]},
                    max_output_tokens=32,
                    provider_call_id=provider_call_id,
                    reservation_id=uuid.uuid4(),
                    session_factory=lambda: session,
                )

        session.existing_entry.status = "settled"
        with self.assertRaises(ProviderCallAlreadySettled):
            await reserve()

    async def test_reservation_attributes_the_connection_for_each_model_purpose(self) -> None:
        llm_connection_id = uuid.uuid4()
        embedding_connection_id = uuid.uuid4()
        rerank_connection_id = uuid.uuid4()

        async def reserve(purpose: str) -> BudgetSession:
            session = BudgetSession()
            session.buckets = [
                type(
                    "Bucket",
                    (),
                    {"spent_cost": Decimal("0"), "reserved_cost": Decimal("0")},
                )()
            ]
            bucket = session.buckets[0]
            with (
                patch(
                    "app.observability.budget.expire_stale_reservations",
                    new=AsyncMock(),
                ),
                patch(
                    "app.observability.budget._expire_locked_bucket",
                    new=AsyncMock(),
                ),
                patch(
                    "app.observability.budget._lock_bucket",
                    new=AsyncMock(return_value=bucket),
                ),
            ):
                runtime = _settings(
                        llm_connection_id=str(llm_connection_id),
                        embedding_connection_id=str(embedding_connection_id),
                        rerank_connection_id=str(rerank_connection_id),
                    )
                connection_id = {
                    "chat": llm_connection_id,
                    "embedding": embedding_connection_id,
                    "rerank": rerank_connection_id,
                }[purpose]
                capability = {
                    "chat": "llm",
                    "embedding": "embedding",
                    "rerank": "rerank",
                }[purpose]
                runtime["approved_price_quotes"] = {
                    f"{connection_id}:{capability}:custom-model": {
                        "id": str(uuid.uuid4()),
                        "billing_mode": "per_token",
                        "cost_basis": "provider_price",
                        "input_price": 1,
                        "output_price": 0 if capability == "embedding" else 2,
                        "request_price": 0,
                    }
                }
                await reserve_model_cost(
                    runtime_settings=runtime,
                    purpose=purpose,
                    provider="openai",
                    model="custom-model",
                    payload={"input": []},
                    max_output_tokens=1,
                    session_factory=lambda: session,
                )
            return session

        llm_session = await reserve("chat")
        embedding_session = await reserve("embedding")
        rerank_session = await reserve("rerank")

        self.assertEqual(
            llm_connection_id, llm_session.added[-1].provider_connection_id
        )
        self.assertEqual(
            embedding_connection_id,
            embedding_session.added[-1].provider_connection_id,
        )
        self.assertEqual(
            rerank_connection_id, rerank_session.added[-1].provider_connection_id
        )

    async def test_snapshot_runs_global_stale_sweep(self) -> None:
        from sqlalchemy.ext.asyncio import AsyncSession

        db = AsyncSession()
        with (
            patch(
                "app.observability.budget.expire_stale_reservations",
                new=AsyncMock(),
            ) as sweep,
            patch.object(db, "get", new=AsyncMock(return_value=None)),
        ):
            await get_budget_snapshot(db, 1.0)
        await db.close()

        sweep.assert_awaited_once_with()

    async def test_settings_never_persist_secrets_and_runtime_uses_environment(self) -> None:
        row = AppSetting(
            key="global",
            value={
                "llm_model": "old-model",
                "llm_api_key": "database-secret-that-must-be-ignored",
            },
        )
        db = SettingsSession(row)
        with patch.object(settings, "llm_api_key", "environment-secret"):
            await update_settings(db, SettingsUpdate(llm_model="new-model"))
            effective = await get_effective_settings(db)
            public = await get_public_settings(db)

        self.assertNotIn("llm_api_key", row.value)
        self.assertEqual("environment-secret", effective["llm_api_key"])
        self.assertTrue(public["llm_api_key_set"])

    async def test_settings_reject_unknown_catalog_price_when_budget_is_enabled(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            await update_settings_endpoint(
                SettingsUpdate(
                    llm_provider="openai",
                    llm_model="unknown-model",
                    max_daily_model_cost=1,
                ),
                user=type("User", (), {"id": uuid.uuid4()})(),
                db=SettingsSession(),
            )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual("model_pricing_not_configured", raised.exception.detail["code"])

    def test_budget_date_rolls_over_at_beijing_midnight(self) -> None:
        before = datetime(2026, 7, 9, 15, 59, 59, tzinfo=timezone.utc)
        after = datetime(2026, 7, 9, 16, 0, 0, tzinfo=timezone.utc)

        self.assertEqual(date(2026, 7, 9), shanghai_budget_date(before))
        self.assertEqual(date(2026, 7, 10), shanghai_budget_date(after))

    def test_catalog_unknown_model_fails_closed(self) -> None:
        with self.assertRaises(ModelPricingConfigurationError):
            resolve_model_prices(
                _settings(llm_pricing_mode="catalog"), "openai", "unknown-model"
            )

    def test_custom_pricing_requires_positive_external_rates(self) -> None:
        with self.assertRaises(ModelPricingConfigurationError):
            resolve_model_prices(
                _settings(llm_input_cost_per_million=0), "openai", "custom-model"
            )

    def test_ollama_pricing_is_always_zero(self) -> None:
        self.assertEqual(
            (Decimal("0"), Decimal("0")),
            resolve_model_prices(_settings(), "ollama", "custom-model"),
        )

    def test_settings_normalize_strips_model_name(self) -> None:
        normalized = _normalize({"llm_model": "  gpt-4o-mini  "})

        self.assertEqual("gpt-4o-mini", normalized["llm_model"])

    def test_reservation_uses_input_bytes_and_output_ceiling(self) -> None:
        reserved = estimate_reserved_cost(
            100,
            200,
            Decimal("1"),
            Decimal("2"),
        )

        self.assertEqual(Decimal("0.0005000000"), reserved)

    def test_local_provider_is_not_wrapped_when_budget_enabled(self) -> None:
        llm = get_llm(
            _settings(llm_provider="dev", llm_model="dev-llm"),
            purpose="chat",
        )

        self.assertNotIsInstance(llm, BudgetedLLM)

    def test_external_provider_is_wrapped_when_configured_budgets_are_zero(self) -> None:
        runtime = _settings(
            max_daily_model_cost=0,
            workspace_daily_budget=0,
            provider_resilience_enabled=False,
        )

        self.assertTrue(budget_enabled(runtime))
        self.assertIsInstance(get_llm(runtime, purpose="chat"), BudgetedLLM)

    def test_resilience_wraps_each_budgeted_external_attempt(self) -> None:
        runtime = _settings(
            provider_resilience_enabled=True,
            llm_base_url="https://provider.example/v1",
            llm_api_key="test",
            embedding_provider="openai",
            embedding_model="embed-model",
            embedding_base_url="https://provider.example/v1",
            embedding_api_key="test",
            embedding_dim=16,
            rerank_provider="api",
            rerank_model="rerank-model",
            rerank_base_url="https://provider.example/v1",
            rerank_api_key="test",
            ocr_provider="openai",
            vision_provider="openai",
        )

        llm = get_llm(runtime, purpose="chat")
        embedder = get_embedder(runtime)
        reranker = get_reranker(runtime)
        ocr = get_ocr_provider(runtime)
        vision = get_vision_provider(runtime)

        self.assertIsInstance(llm, ResilientLLM)
        self.assertIsInstance(llm.delegate, BudgetedLLM)
        self.assertIsInstance(embedder, ResilientEmbedding)
        self.assertIsInstance(embedder.delegate, BudgetedEmbedding)
        self.assertIsInstance(reranker, ResilientReranker)
        self.assertIsInstance(reranker.delegate, BudgetedReranker)
        self.assertIsInstance(ocr, ResilientOcr)
        self.assertIsInstance(ocr.delegate, BudgetedOcr)
        self.assertIsInstance(vision, ResilientVision)
        self.assertIsInstance(vision.delegate, BudgetedVision)

    def test_provider_probe_uses_explicit_conservative_price_without_quote(self) -> None:
        connection_id = uuid.uuid4()
        for capability in ("llm", "embedding"):
            with self.subTest(capability=capability):
                pricing = resolve_runtime_pricing(
                    {
                        f"{capability}_connection_id": str(connection_id),
                        f"{capability}_available_models": ["previously-verified-model"],
                        "provider_probe_capability": capability,
                        "provider_probe_fallback_price": {"request_price": 0.01},
                    },
                    "openai",
                    "candidate-model",
                    "provider_probe",
                )

                self.assertEqual("per_request", pricing["billing_mode"])
                self.assertEqual(
                    "conservative_probe_fallback", pricing["cost_basis"]
                )
                self.assertEqual(Decimal("0.0100000000"), pricing["request_price"])
                self.assertIsNone(pricing["price_quote_id"])

    def test_cost_basis_column_accepts_conservative_probe_fallback(self) -> None:
        cost_basis = "conservative_probe_fallback"
        column_length = ModelCostEntry.__table__.c.cost_basis.type.length

        self.assertEqual(27, len(cost_basis))
        self.assertEqual(32, column_length)

    def test_embedding_pricing_failures_have_actionable_codes(self) -> None:
        connection_id = uuid.uuid4()
        cases = (
            (
                {
                    "provider_connection_id": str(uuid.uuid4()),
                    "llm_pricing_mode": "custom",
                    "llm_input_cost_per_million": 1,
                    "llm_output_cost_per_million": 1,
                },
                "embedding",
                "embedding_connection_not_configured",
            ),
            (
                {"embedding_connection_id": str(connection_id), "approved_price_quotes": {}},
                "embedding",
                "embedding_price_not_approved",
            ),
            (
                {
                    "embedding_connection_id": str(connection_id),
                    "embedding_available_models": ["other-model"],
                    "approved_price_quotes": {},
                },
                "embedding",
                "embedding_model_unavailable",
            ),
            (
                {
                    "embedding_connection_id": str(connection_id),
                    "embedding_available_models": ["other-model"],
                    "approved_price_quotes": {
                        f"{connection_id}:embedding:embedding-model": {
                            "id": str(uuid.uuid4())
                        }
                    },
                },
                "embedding",
                "embedding_model_unavailable",
            ),
            (
                {
                    "embedding_connection_id": str(connection_id),
                    "embedding_available_models": ["embedding-model"],
                    "provider_probe_fallback_price": {"request_price": 0.01},
                },
                "embedding",
                "embedding_price_not_approved",
            ),
            (
                {
                    "embedding_connection_id": str(connection_id),
                    "embedding_available_models": ["embedding-model"],
                    "provider_probe_capability": "embedding",
                    "provider_probe_fallback_price": {"request_price": 0},
                },
                "provider_probe",
                "embedding_price_not_approved",
            ),
            (
                {
                    "embedding_connection_id": str(connection_id),
                    "embedding_available_models": ["embedding-model"],
                    "provider_probe_capability": "embedding",
                    "provider_probe_fallback_price": {"request_price": -0.01},
                },
                "provider_probe",
                "embedding_price_not_approved",
            ),
        )

        for runtime, purpose, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                with self.assertRaises(ModelPricingConfigurationError) as raised:
                    resolve_runtime_pricing(
                        runtime,
                        "openai",
                        "embedding-model",
                        purpose,
                    )
                self.assertEqual(expected_code, raised.exception.code)

    async def test_generate_reserves_and_settles_provider_usage(self) -> None:
        delegate = FakeLLM()
        reservation = CostReservation(
            entry_id=uuid.uuid4(),
            budget_date=date(2026, 7, 10),
            reserved_cost=Decimal("0.01"),
            input_price=Decimal("1"),
            output_price=Decimal("2"),
        )
        wrapper = BudgetedLLM(
            delegate,
            runtime_settings=_settings(),
            provider="openai",
            model="custom-model",
            purpose="query_rewrite",
        )

        with (
            patch(
                "app.observability.budget.reserve_model_cost",
                new=AsyncMock(return_value=reservation),
            ) as reserve,
            patch(
                "app.observability.budget.settle_model_cost",
                new=AsyncMock(return_value=Decimal("0.00002")),
            ) as settle,
        ):
            result = await wrapper.generate([{"role": "user", "content": "hello"}])

        self.assertEqual(512, delegate.generate_kwargs["max_tokens"])
        self.assertEqual(0.00002, result.cost)
        reserve.assert_awaited_once()
        settle.assert_awaited_once()
        self.assertEqual(10, settle.await_args.kwargs["token_in"])
        self.assertEqual(5, settle.await_args.kwargs["token_out"])

    async def test_cancelled_stream_charges_full_reservation(self) -> None:
        delegate = FakeLLM()
        reservation = CostReservation(
            entry_id=uuid.uuid4(),
            budget_date=date(2026, 7, 10),
            reserved_cost=Decimal("0.01"),
            input_price=Decimal("1"),
            output_price=Decimal("2"),
        )
        wrapper = BudgetedLLM(
            delegate,
            runtime_settings=_settings(),
            provider="openai",
            model="custom-model",
            purpose="chat",
        )

        with (
            patch(
                "app.observability.budget.reserve_model_cost",
                new=AsyncMock(return_value=reservation),
            ),
            patch(
                "app.observability.budget.settle_model_cost",
                new=AsyncMock(return_value=Decimal("0.01")),
            ) as settle,
        ):
            stream = wrapper.stream([{"role": "user", "content": "hello"}])
            self.assertEqual("a", await anext(stream))
            await stream.aclose()

        self.assertEqual(2048, delegate.stream_kwargs["max_tokens"])
        settle.assert_awaited_once()
        self.assertTrue(settle.await_args.kwargs["charge_full"])
        self.assertEqual("stream_missing_usage", settle.await_args.kwargs["reason"])


if __name__ == "__main__":
    unittest.main()
