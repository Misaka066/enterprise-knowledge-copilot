import unittest
import asyncio
from datetime import date
from decimal import Decimal
from unittest.mock import patch
import uuid

from app.observability.budget import ModelBudgetExceededError
from app.observability.execution_meter import (
    ExecutionCallLimitError,
    InvocationPricing,
    MeteredLLM,
    use_execution_meter,
)
from app.providers.base import LLMResult, ProviderRequestNotSentError
from app.providers.resilience import FailoverLLM, ResilientLLM, RetryPolicy
from app.providers.registry import get_embedder, get_llm
import httpx


class _LLM:
    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        return LLMResult(content="ok", token_in=3, token_out=2, cost=0.01)


class _BudgetFailingLLM:
    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        raise ModelBudgetExceededError(
            budget_date=date(2026, 7, 15),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.01"),
        )

    async def stream(self, messages: list[dict], **kwargs):
        raise ModelBudgetExceededError(
            budget_date=date(2026, 7, 15),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.01"),
        )
        yield  # pragma: no cover - makes this an async generator


class _FlakyLLM:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        self.calls += 1
        if self.calls <= self.failures:
            raise httpx.ConnectError("temporary provider failure")
        return LLMResult(content="ok")

    async def stream(self, messages: list[dict], **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise httpx.ConnectError("temporary provider failure")
        yield "ok"


class _MemoryStore:
    async def before_call(self, route: str) -> str:
        return "closed"

    async def record_success(self, route: str) -> None:
        return None

    async def record_failure(self, route: str) -> None:
        return None


class _ConnectThenNotSentLLM:
    def __init__(self) -> None:
        self.calls = 0

    def _fail(self) -> None:
        self.calls += 1
        if self.calls == 1:
            raise httpx.ConnectError("fixture connection failure")
        raise ProviderRequestNotSentError("fixture sticky guard blocked dispatch")

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        self._fail()

    async def stream(self, messages: list[dict], **kwargs):
        self._fail()
        yield  # pragma: no cover - keeps the streaming provider interface


def _pricing(request_price: str) -> InvocationPricing:
    return InvocationPricing(
        input_price=Decimal("0"),
        output_price=Decimal("0"),
        request_price=Decimal(request_price),
        billing_mode="per_request",
        cost_basis="test",
    )


class RagExecutionMeterTest(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_retry_preserves_first_transport_cost_without_second_charge(self) -> None:
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                raw = _ConnectThenNotSentLLM()
                provider = ResilientLLM(
                    MeteredLLM(
                        raw, purpose="eval_metric", pricing=_pricing("0.10"),
                        provider="fixture", model="fixture", route_id="fixture",
                    ),
                    provider="fixture", model="fixture", purpose="eval_metric",
                    route_id="fixture", store=_MemoryStore(),
                    policy=RetryPolicy(attempts=2, base_seconds=0, max_seconds=0),
                )
                with (
                    patch("app.observability.metrics.observe_provider_attempt") as attempts,
                    patch("app.observability.metrics.observe_provider_retry") as retries,
                    use_execution_meter(call_limit=2) as meter,
                ):
                    with self.assertRaises(ProviderRequestNotSentError):
                        if streaming:
                            async for _ in provider.stream([]):
                                self.fail("blocked fixture must not produce a token")
                        else:
                            await provider.generate([])
                self.assertEqual(2, raw.calls)
                self.assertEqual([True, False], [record.counted for record in meter.records])
                self.assertEqual([0.1, 0.0], [record.cost for record in meter.records])
                self.assertEqual([1, 2], [record.attempt for record in meter.records])
                self.assertEqual(1, meter.summary().model_calls)
                self.assertEqual(0.1, meter.summary().cost)
                self.assertEqual(1, meter.remaining_calls)
                self.assertEqual(1, attempts.call_count)
                retries.assert_not_called()

    async def test_retry_attempts_are_metered_and_costed_individually(self) -> None:
        raw = _FlakyLLM(failures=2)
        provider = MeteredLLM(
            raw,
            purpose="chat",
            pricing=_pricing("0.10"),
            provider="primary",
            model="model-a",
            route_id="primary-route",
        )
        resilient = ResilientLLM(
            provider,
            provider="primary",
            model="model-a",
            purpose="chat",
            route_id="primary-route",
            store=_MemoryStore(),
            policy=RetryPolicy(attempts=3, base_seconds=0, max_seconds=0),
        )

        with patch("app.observability.execution_meter.log_event") as log:
            with use_execution_meter(call_limit=3) as meter:
                result = await resilient.generate([])

        self.assertEqual("ok", result.content)
        self.assertEqual(3, raw.calls)
        self.assertEqual(3, meter.summary().model_calls)
        self.assertEqual(0.3, meter.summary().cost)
        self.assertEqual([1, 2, 3], [record.attempt for record in meter.records])
        self.assertEqual({"primary"}, {record.provider for record in meter.records})
        self.assertEqual(3, len({record.model_call_id for record in meter.records}))
        self.assertTrue(
            all(uuid.UUID(record.model_call_id) for record in meter.records)
        )
        self.assertEqual(3, log.call_count)
        self.assertEqual(
            [0, 1, 2],
            [call.kwargs["retry_count"] for call in log.call_args_list],
        )
        self.assertEqual(
            [0.1, 0.1, 0.1],
            [call.kwargs["cost_usd"] for call in log.call_args_list],
        )

    async def test_separate_logical_calls_start_a_new_attempt_sequence(self) -> None:
        raw = _FlakyLLM(failures=0)
        provider = ResilientLLM(
            MeteredLLM(
                raw,
                purpose="chat",
                pricing=_pricing("0.10"),
                provider="primary",
                model="model-a",
                route_id="primary-route",
            ),
            provider="primary",
            model="model-a",
            purpose="chat",
            route_id="primary-route",
            store=_MemoryStore(),
            policy=RetryPolicy(attempts=2, base_seconds=0, max_seconds=0),
        )

        with use_execution_meter(call_limit=2) as meter:
            await provider.generate([])
            await provider.generate([])

        self.assertEqual([1, 1], [record.attempt for record in meter.records])

    async def test_call_limit_stops_a_retry_before_a_third_provider_attempt(self) -> None:
        raw = _FlakyLLM(failures=3)
        provider = MeteredLLM(
            raw,
            purpose="chat",
            pricing=_pricing("0.10"),
            provider="primary",
            model="model-a",
            route_id="primary-route",
        )
        resilient = ResilientLLM(
            provider,
            provider="primary",
            model="model-a",
            purpose="chat",
            route_id="primary-route",
            store=_MemoryStore(),
            policy=RetryPolicy(attempts=3, base_seconds=0, max_seconds=0),
        )

        with use_execution_meter(call_limit=2) as meter:
            with self.assertRaises(ExecutionCallLimitError):
                await resilient.generate([])

        self.assertEqual(2, raw.calls)
        self.assertEqual(2, meter.summary().model_calls)
        self.assertEqual(0.2, meter.summary().cost)

    async def test_fallback_uses_its_own_route_and_price(self) -> None:
        primary_raw = _FlakyLLM(failures=1)
        fallback_raw = _FlakyLLM(failures=0)
        primary = ResilientLLM(
            MeteredLLM(
                primary_raw,
                purpose="chat",
                pricing=_pricing("0.10"),
                provider="primary",
                model="model-a",
                route_id="primary-route",
            ),
            provider="primary",
            model="model-a",
            purpose="chat",
            route_id="primary-route",
            store=_MemoryStore(),
            policy=RetryPolicy(attempts=1, base_seconds=0, max_seconds=0),
        )
        fallback = ResilientLLM(
            MeteredLLM(
                fallback_raw,
                purpose="chat",
                pricing=_pricing("0.20"),
                provider="fallback",
                model="model-b",
                route_id="fallback-route",
            ),
            provider="fallback",
            model="model-b",
            purpose="chat",
            route_id="fallback-route",
            store=_MemoryStore(),
            policy=RetryPolicy(attempts=1, base_seconds=0, max_seconds=0),
        )

        with use_execution_meter(call_limit=2) as meter:
            result = await FailoverLLM(
                primary,
                fallback,
                primary_label="primary:model-a",
                fallback_label="fallback:model-b",
            ).generate([])

        self.assertEqual("ok", result.content)
        self.assertEqual(1, primary_raw.calls)
        self.assertEqual(1, fallback_raw.calls)
        self.assertEqual(2, meter.summary().model_calls)
        self.assertEqual(0.3, meter.summary().cost)
        self.assertEqual(
            [("primary", "model-a"), ("fallback", "model-b")],
            [(record.provider, record.model) for record in meter.records],
        )

    async def test_stream_retry_before_delta_is_metered_per_attempt(self) -> None:
        raw = _FlakyLLM(failures=1)
        provider = ResilientLLM(
            MeteredLLM(
                raw,
                purpose="chat",
                pricing=_pricing("0.10"),
                provider="primary",
                model="model-a",
                route_id="primary-route",
            ),
            provider="primary",
            model="model-a",
            purpose="chat",
            route_id="primary-route",
            store=_MemoryStore(),
            policy=RetryPolicy(attempts=2, base_seconds=0, max_seconds=0),
        )

        with use_execution_meter(call_limit=2) as meter:
            values = [value async for value in provider.stream([])]

        self.assertEqual(["ok"], values)
        self.assertEqual(2, raw.calls)
        self.assertEqual(2, meter.summary().model_calls)

    async def test_denied_budget_reservation_records_zero_actual_cost(self) -> None:
        with use_execution_meter(call_limit=7) as meter:
            provider = MeteredLLM(
                _BudgetFailingLLM(), purpose="chat", estimated_cost=0.01
            )
            with self.assertRaises(ModelBudgetExceededError):
                await provider.generate([])

        summary = meter.summary()
        self.assertEqual(0, summary.model_calls)
        self.assertEqual(0.0, summary.cost)
        self.assertEqual({}, summary.calls_by_purpose)
        self.assertEqual(1, len(meter.records))
        self.assertFalse(meter.records[0].counted)

    async def test_denied_stream_budget_reservation_records_zero_actual_cost(self) -> None:
        with use_execution_meter(call_limit=7) as meter:
            provider = MeteredLLM(
                _BudgetFailingLLM(), purpose="chat", estimated_cost=0.01
            )
            with self.assertRaises(ModelBudgetExceededError):
                async for _ in provider.stream([]):
                    pass

        summary = meter.summary()
        self.assertEqual(0, summary.model_calls)
        self.assertEqual(0.0, summary.cost)
        self.assertEqual({}, summary.calls_by_purpose)
        self.assertEqual(1, len(meter.records))
        self.assertFalse(meter.records[0].counted)

    async def test_concurrent_execution_contexts_do_not_share_counts(self) -> None:
        async def run(purpose: str, calls: int):
            with use_execution_meter(call_limit=7) as meter:
                provider = MeteredLLM(_LLM(), purpose=purpose)
                for _ in range(calls):
                    await asyncio.sleep(0)
                    await provider.generate([])
            return meter.summary()

        first, second = await asyncio.gather(run("chat", 2), run("verifier", 3))

        self.assertEqual({"chat": 2}, first.calls_by_purpose)
        self.assertEqual({"verifier": 3}, second.calls_by_purpose)
        self.assertEqual(2, first.model_calls)
        self.assertEqual(3, second.model_calls)

    async def test_counts_each_provider_request_and_enforces_the_limit(self) -> None:
        with use_execution_meter(call_limit=2) as meter:
            provider = MeteredLLM(_LLM(), purpose="verifier")
            await provider.generate([{"role": "user", "content": "one"}])
            await provider.generate([{"role": "user", "content": "two"}])

            with self.assertRaises(ExecutionCallLimitError):
                await provider.generate([{"role": "user", "content": "three"}])

        summary = meter.summary()
        self.assertEqual(2, summary.model_calls)
        self.assertEqual({"verifier": 2}, summary.calls_by_purpose)
        self.assertEqual(0.02, summary.cost)
        self.assertEqual(6, summary.token_in)
        self.assertEqual(4, summary.token_out)

    async def test_registry_meters_llm_and_embedding_without_a_daily_budget(self) -> None:
        runtime = {
            "llm_provider": "dev",
            "llm_model": "dev-llm",
            "embedding_provider": "dev",
            "embedding_model": "dev-embedding",
            "embedding_dim": 8,
            "max_daily_model_cost": 0,
            "workspace_daily_budget": 0,
        }

        with use_execution_meter(call_limit=7) as meter:
            await get_embedder(runtime).embed(["query"])
            await get_llm(runtime, purpose="chat").generate(
                [{"role": "user", "content": "question"}]
            )

        summary = meter.summary()
        self.assertEqual(2, summary.model_calls)
        self.assertEqual({"embedding": 1, "chat": 1}, summary.calls_by_purpose)


if __name__ == "__main__":
    unittest.main()
