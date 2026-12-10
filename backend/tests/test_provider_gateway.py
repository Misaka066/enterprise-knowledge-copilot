import unittest
import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx

from app.observability.budget import CostReservation
from app.observability.context import bind_context, reset_context
from app.observability.cost_context import (
    CostAttribution,
    reset_cost_attribution,
    set_cost_attribution,
)
from app.providers.base import LLMResult
from app.providers.gateway import ProviderCallContext, ProviderGateway


class _LLM:
    async def generate(self, messages, **kwargs):
        return LLMResult(content="ok", token_in=3, token_out=2)

    async def stream(self, messages, **kwargs):
        yield "o"
        yield "k"


class _Store:
    async def before_call(self, route: str) -> str:
        return "closed"

    async def record_success(self, route: str) -> None:
        return None

    async def record_failure(self, route: str):
        return None


class _RetryingLLM:
    def __init__(self, *, always_fail: bool = False) -> None:
        self.calls = 0
        self.always_fail = always_fail

    async def generate(self, messages, **kwargs):
        self.calls += 1
        if self.always_fail or self.calls < 3:
            raise httpx.ConnectError("transient")
        return LLMResult(content="ok", token_in=3, token_out=2)

    async def stream(self, messages, **kwargs):
        self.calls += 1
        if self.always_fail or self.calls < 3:
            raise httpx.ConnectError("transient")
        yield "ok"


class ProviderGatewayTest(unittest.IsolatedAsyncioTestCase):
    def test_current_context_carries_required_call_identity(self) -> None:
        workspace_id = uuid.uuid4()
        user_id = uuid.uuid4()
        observation_token = bind_context(request_id="req-1")
        attribution_token = set_cost_attribution(
            CostAttribution(
                workspace_id=workspace_id,
                user_id=user_id,
                request_id="req-1",
                logical_request_key="turn-abc",
            )
        )
        try:
            context = ProviderCallContext.current(purpose="chat")
        finally:
            reset_cost_attribution(attribution_token)
            reset_context(observation_token)

        context.validate()
        self.assertEqual(workspace_id, context.workspace_id)
        self.assertEqual(user_id, context.user_id)
        self.assertEqual("req-1", context.request_id)
        self.assertEqual("turn-abc:chat:1", context.idempotency_key)

    def test_attributed_calls_reuse_stable_ledger_identity(self) -> None:
        workspace_id = uuid.uuid4()
        user_id = uuid.uuid4()
        attribution_token = set_cost_attribution(
            CostAttribution(
                workspace_id=workspace_id,
                user_id=user_id,
                request_id="turn-1",
                logical_request_key="turn-1",
            )
        )
        try:
            first = ProviderCallContext.current(purpose="chat")
            second = ProviderCallContext.current(purpose="chat")
            router = ProviderCallContext.current(purpose="router")
        finally:
            reset_cost_attribution(attribution_token)

        # Sequence advances within a turn so multi-call purposes do not collide,
        # but the first call of a purpose is deterministic across process restarts
        # when the logical key is rebuilt with a fresh sequence counter.
        self.assertEqual("turn-1:chat:1", first.idempotency_key)
        self.assertEqual("turn-1:chat:2", second.idempotency_key)
        self.assertEqual("turn-1:router:1", router.idempotency_key)
        self.assertNotEqual(first.provider_call_id, second.provider_call_id)
        self.assertNotEqual(first.provider_call_id, router.provider_call_id)

        attribution_token = set_cost_attribution(
            CostAttribution(
                workspace_id=workspace_id,
                user_id=user_id,
                request_id="turn-1",
                logical_request_key="turn-1",
            )
        )
        try:
            replayed = ProviderCallContext.current(purpose="chat")
        finally:
            reset_cost_attribution(attribution_token)
        self.assertEqual(first.provider_call_id, replayed.provider_call_id)
        self.assertEqual(first.reservation_id, replayed.reservation_id)
        self.assertEqual(first.idempotency_key, replayed.idempotency_key)

    def test_worker_retry_attempts_get_distinct_ledger_identity(self) -> None:
        # A worker retry re-enters with a fresh execution context, so the
        # in-process call counter restarts at 1. Without the persisted attempt
        # the retry re-derived attempt 1's provider_call_id and the budget layer
        # raised provider_call_already_settled, masking the real provider error.
        job_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        user_id = uuid.uuid4()

        def call_once(attempt: int) -> ProviderCallContext:
            attribution_token = set_cost_attribution(
                CostAttribution(
                    workspace_id=workspace_id,
                    user_id=user_id,
                    request_id=str(job_id),
                    logical_request_key=str(job_id),
                    logical_request_attempt=attempt,
                )
            )
            try:
                return ProviderCallContext.current(purpose="embedding")
            finally:
                reset_cost_attribution(attribution_token)

        first, second, third = call_once(1), call_once(2), call_once(3)
        self.assertEqual(f"{job_id}:1:embedding:1", first.idempotency_key)
        self.assertEqual(f"{job_id}:2:embedding:1", second.idempotency_key)
        self.assertNotEqual(first.provider_call_id, second.provider_call_id)
        self.assertNotEqual(first.provider_call_id, third.provider_call_id)
        self.assertNotEqual(second.provider_call_id, third.provider_call_id)
        self.assertNotEqual(first.reservation_id, second.reservation_id)

        # Same (job, attempt) stays replayable so an in-attempt retry still
        # settles against its own reserved entry instead of double-billing.
        self.assertEqual(second.provider_call_id, call_once(2).provider_call_id)

    def test_attributed_calls_without_attempt_keep_legacy_key_shape(self) -> None:
        # Only the two worker sites pass an attempt. Every other caller must
        # keep the exact pre-existing ledger key so turn identities are stable.
        attribution_token = set_cost_attribution(
            CostAttribution(
                workspace_id=uuid.uuid4(),
                user_id=uuid.uuid4(),
                request_id="turn-9",
                logical_request_key="turn-9",
            )
        )
        try:
            first = ProviderCallContext.current(purpose="chat")
            second = ProviderCallContext.current(purpose="chat")
        finally:
            reset_cost_attribution(attribution_token)
        self.assertEqual("turn-9:chat:1", first.idempotency_key)
        self.assertEqual("turn-9:chat:2", second.idempotency_key)

    def test_explicit_idempotency_key_is_stable_across_calls(self) -> None:
        attribution_token = set_cost_attribution(
            CostAttribution(
                workspace_id=uuid.uuid4(),
                user_id=uuid.uuid4(),
                idempotency_key="client-key:chat",
            )
        )
        try:
            first = ProviderCallContext.current(purpose="chat")
            second = ProviderCallContext.current(purpose="chat")
        finally:
            reset_cost_attribution(attribution_token)
        self.assertEqual(first.provider_call_id, second.provider_call_id)
        self.assertEqual(first.reservation_id, second.reservation_id)
        self.assertEqual("client-key:chat", first.idempotency_key)

    async def test_generate_uses_one_reservation_and_settlement(self) -> None:
        gateway = ProviderGateway()
        context = ProviderCallContext(
            workspace_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            purpose="chat",
            request_id="req-2",
            idempotency_key="turn-1:answer",
            provider_call_id=uuid.uuid4(),
            reservation_id=uuid.uuid4(),
        )
        reservation = CostReservation(
            entry_id=uuid.uuid4(),
            provider_call_id=uuid.uuid4(),
            reservation_id=uuid.uuid4(),
            budget_date=date(2026, 7, 23),
            reserved_cost=Decimal("0.01"),
            input_price=Decimal("1"),
            output_price=Decimal("2"),
        )

        with (
            patch(
                "app.observability.budget.reserve_model_cost",
                new=AsyncMock(return_value=reservation),
            ) as reserve,
            patch(
                "app.observability.budget.settle_model_cost",
                new=AsyncMock(return_value=Decimal("0.00001")),
            ) as settle,
        ):
            result = await gateway.generate(
                _LLM(),
                context=context,
                runtime_settings={"workspace_id": str(context.workspace_id)},
                provider="openai",
                model="gpt-test",
                messages=[{"role": "user", "content": "hello"}],
                max_output_tokens=128,
                session_factory=lambda: None,
            )

        self.assertEqual(0.00001, result.cost)
        reserve.assert_awaited_once()
        self.assertEqual("req-2", reserve.await_args.kwargs["request_id"])
        self.assertEqual(
            "turn-1:answer", reserve.await_args.kwargs["idempotency_key"]
        )
        self.assertIsInstance(reserve.await_args.kwargs["provider_call_id"], uuid.UUID)
        self.assertIsInstance(reserve.await_args.kwargs["reservation_id"], uuid.UUID)
        settle.assert_awaited_once()
        self.assertEqual(3, settle.await_args.kwargs["token_in"])
        self.assertEqual(2, settle.await_args.kwargs["token_out"])

    async def test_release_settles_zero_cost_before_provider_attempt(self) -> None:
        gateway = ProviderGateway()
        reservation = CostReservation(
            entry_id=uuid.uuid4(),
            budget_date=date(2026, 7, 23),
            reserved_cost=Decimal("0.01"),
            input_price=Decimal("1"),
            output_price=Decimal("2"),
        )

        with patch(
            "app.observability.budget.settle_model_cost",
            new=AsyncMock(return_value=Decimal("0")),
        ) as settle:
            await gateway.release(reservation, session_factory=lambda: None)

        settle.assert_awaited_once()
        self.assertEqual(0, settle.await_args.kwargs["token_in"])
        self.assertEqual(0, settle.await_args.kwargs["token_out"])
        self.assertFalse(settle.await_args.kwargs["charge_full"])

    async def test_invoke_reserves_and_settles_raw_provider_usage(self) -> None:
        gateway = ProviderGateway()
        context = ProviderCallContext(
            workspace_id=None,
            user_id=uuid.uuid4(),
            purpose="provider_probe",
            request_id="req-probe",
            idempotency_key="req-probe:model-a",
            provider_call_id=uuid.uuid4(),
            reservation_id=uuid.uuid4(),
        )
        reservation = CostReservation(
            entry_id=uuid.uuid4(),
            budget_date=date(2026, 7, 23),
            reserved_cost=Decimal("0.01"),
            input_price=Decimal("1"),
            output_price=Decimal("2"),
        )
        operation = AsyncMock(return_value={"usage": (2, 1)})

        with (
            patch(
                "app.observability.budget.reserve_model_cost",
                new=AsyncMock(return_value=reservation),
            ) as reserve,
            patch(
                "app.observability.budget.settle_model_cost",
                new=AsyncMock(return_value=Decimal("0.000004")),
            ) as settle,
        ):
            result = await gateway.invoke(
                operation,
                context=context,
                runtime_settings={"provider_probe_capability": "llm"},
                provider="openai",
                model="model-a",
                payload={"messages": [{"role": "user", "content": "ping"}]},
                max_output_tokens=16,
                session_factory=lambda: None,
                result_usage=lambda value: value["usage"],
            )

        self.assertEqual({"usage": (2, 1)}, result)
        operation.assert_awaited_once()
        reserve.assert_awaited_once()
        self.assertEqual("provider_probe", reserve.await_args.kwargs["purpose"])
        settle.assert_awaited_once()
        self.assertEqual(2, settle.await_args.kwargs["token_in"])
        self.assertEqual(1, settle.await_args.kwargs["token_out"])

    async def _check_registry_retry_ledger(self, *, stream=False, always_fail=False):
        from app.providers.registry import get_llm
        delegate = _RetryingLLM(always_fail=always_fail)
        contexts = []

        async def reserve_call(**kwargs):
            contexts.append(kwargs["provider_call_id"])
            return CostReservation(
                entry_id=uuid.uuid4(), budget_date=date(2026, 7, 24),
                reserved_cost=Decimal("0.01"), input_price=Decimal("1"), output_price=Decimal("2"),
            )

        with (
            patch("app.providers.registry._raw_llm", return_value=delegate),
            patch("app.providers.resilience.circuit_store", return_value=_Store()),
            patch("app.observability.budget.reserve_model_cost", new=AsyncMock(side_effect=reserve_call)) as reserve,
            patch("app.observability.budget.settle_model_cost", new=AsyncMock(return_value=Decimal("0.01"))) as settle,
        ):
            wrapper = get_llm({
                "llm_provider": "openai", "llm_model": "test", "provider_resilience_enabled": True,
                "provider_retry_attempts": 3, "provider_retry_base_seconds": 0, "provider_retry_max_seconds": 0,
                "llm_pricing_mode": "custom", "llm_input_cost_per_million": 1, "llm_output_cost_per_million": 2,
            }, purpose="chat")
            if always_fail:
                with self.assertRaises(httpx.ConnectError):
                    await wrapper.generate([])
            elif stream:
                self.assertEqual(["ok"], [chunk async for chunk in wrapper.stream([])])
            else:
                self.assertEqual("ok", (await wrapper.generate([])).content)

        self.assertEqual(3, delegate.calls)
        self.assertEqual(3, reserve.await_count)
        self.assertEqual(3, len(set(contexts)))
        self.assertEqual(3, settle.await_count)
        for call in settle.await_args_list[:3 if always_fail else 2]:
            self.assertTrue(call.kwargs["charge_full"])
        if not always_fail:
            self.assertFalse(settle.await_args_list[-1].kwargs["charge_full"])

    async def test_registry_retries_generate_with_separate_reservations(self):
        await self._check_registry_retry_ledger()

    async def test_registry_retries_stream_with_separate_reservations(self):
        await self._check_registry_retry_ledger(stream=True)

    async def test_registry_charges_every_exhausted_attempt(self):
        await self._check_registry_retry_ledger(always_fail=True)

    async def test_retry_budget_rejection_prevents_dispatch_and_failover(self):
        from app.providers.registry import get_llm
        delegate = _RetryingLLM()
        reservation = CostReservation(entry_id=uuid.uuid4(), budget_date=date(2026, 7, 24),
            reserved_cost=Decimal("0.01"), input_price=Decimal("1"), output_price=Decimal("2"))
        with (
            patch("app.providers.registry._raw_llm", return_value=delegate),
            patch("app.providers.resilience.circuit_store", return_value=_Store()),
            patch("app.observability.budget.reserve_model_cost", new=AsyncMock(
                side_effect=[reservation, RuntimeError("evaluation_domain_budget_exceeded")])) as reserve,
            patch("app.observability.budget.settle_model_cost", new=AsyncMock(return_value=Decimal("0.01"))) as settle,
        ):
            wrapper = get_llm({
                "llm_provider": "openai", "llm_model": "test", "provider_resilience_enabled": True,
                "provider_retry_base_seconds": 0, "provider_retry_max_seconds": 0,
                "llm_pricing_mode": "custom", "llm_input_cost_per_million": 1, "llm_output_cost_per_million": 2,
                "llm_fallback": {"llm_provider": "openai", "llm_model": "fallback"},
            }, purpose="chat")
            with self.assertRaisesRegex(RuntimeError, "evaluation_domain_budget_exceeded"):
                await wrapper.generate([])
        self.assertEqual(1, delegate.calls)
        self.assertEqual(2, reserve.await_count)
        self.assertEqual(1, settle.await_count)


if __name__ == "__main__":
    unittest.main()
