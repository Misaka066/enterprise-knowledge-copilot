"""Wrap-up batch: provider bodies that are not model responses fail loudly, and
only provably unbilled failures settle at zero (the ledger stays fail-closed)."""

import unittest
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

from app.api.v1.retrieval_debug import retrieval_debug
from app.deps import AuthContext
from app.observability.budget import BudgetedLLM, CostReservation, ModelBudgetExceededError
from app.providers.base import ProviderInvalidResponseError, ProviderRequestNotSentError
from app.providers.billing import unbilled_failure_reason
from app.providers.gateway import ProviderGateway
from app.providers.openai_compatible import OpenAICompatibleEmbedding, OpenAICompatibleLLM
from app.providers.resilience import (
    ProviderCircuitOpenError,
    ResilientLLM,
    RetryPolicy,
    is_retryable_provider_error,
    retry_async,
)
from app.schemas.retrieval import RetrievalDebugRequest

MAINTENANCE = "<!DOCTYPE html><html><body>系统维护中，预计 10 月 1 日恢复</body></html>"


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://gateway.test/v1/chat/completions")
    return httpx.HTTPStatusError(
        f"{status}", request=request, response=httpx.Response(status, request=request)
    )


def _client_for(handler):
    """Patch httpx.AsyncClient in the adapter module with a MockTransport."""

    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("event_hooks", None)
        return real(transport=httpx.MockTransport(handler), timeout=kwargs.get("timeout"))

    return patch("app.providers.openai_compatible.httpx.AsyncClient", side_effect=factory)


def _reservation() -> CostReservation:
    return CostReservation(
        entry_id=uuid.uuid4(),
        budget_date=date(2026, 9, 23),
        reserved_cost=Decimal("0.02"),
        input_price=Decimal("1"),
        output_price=Decimal("2"),
    )


class AdapterResponseValidationTest(unittest.IsolatedAsyncioTestCase):
    def _llm(self) -> OpenAICompatibleLLM:
        return OpenAICompatibleLLM("https://gateway.test/v1", "k", "m")

    async def test_html_maintenance_page_is_a_gateway_failure_not_an_empty_answer(self):
        cases = {
            "content type": dict(headers={"content-type": "text/html; charset=utf-8"}),
            "sniffed body": dict(headers={"content-type": "application/octet-stream"}),
        }
        for label, response in cases.items():
            with self.subTest(label):
                handler = lambda request, response=response: httpx.Response(  # noqa: E731
                    200, text=MAINTENANCE, **response
                )
                with _client_for(handler):
                    with self.assertRaises(ProviderInvalidResponseError) as raised:
                        await self._llm().generate([{"role": "user", "content": "hi"}])
                    self.assertTrue(raised.exception.gateway_page)
                    with self.assertRaises(ProviderInvalidResponseError) as streamed:
                        async for _ in self._llm().stream([{"role": "user", "content": "hi"}]):
                            self.fail("a maintenance page must not yield text")
                    self.assertTrue(streamed.exception.gateway_page)

    async def test_stream_without_any_event_or_with_error_event_fails(self):
        bodies = {
            "json error body": ('{"error": {"message": "quota"}}', "error_body"),
            "no event at all": ("\n\nkeep-alive\n", "empty_stream"),
            "error event": ('data: {"error": {"message": "upstream"}}\n\n', "stream_error_event"),
        }
        for label, (body, reason) in bodies.items():
            with self.subTest(label):
                handler = lambda request, body=body: httpx.Response(  # noqa: E731
                    200, text=body, headers={"content-type": "text/event-stream"}
                )
                with _client_for(handler):
                    with self.assertRaises(ProviderInvalidResponseError) as raised:
                        async for _ in self._llm().stream([]):
                            pass
                self.assertEqual(reason, raised.exception.reason)
                self.assertFalse(raised.exception.gateway_page)

    async def test_body_decides_not_a_mislabelled_content_type(self):
        """Review P1: valid JSON / SSE sent as text/html is still an answer."""

        ok = {"choices": [{"message": {"content": "答"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        html_header = {"content-type": "text/html; charset=utf-8"}
        with _client_for(lambda request: httpx.Response(200, json=ok, headers=html_header)):
            self.assertEqual("答", (await self._llm().generate([])).content)
        sse = '\ufeffdata: {"choices":[{"delta":{"content":"好"}}]}\n\ndata: [DONE]\n\n'
        with _client_for(lambda request: httpx.Response(200, text=sse, headers=html_header)):
            self.assertEqual(["好"], [delta async for delta in self._llm().stream([])])
        # A relay that ignores stream=true and answers with one JSON completion.
        with _client_for(lambda request: httpx.Response(200, json=ok)):
            self.assertEqual(["答"], [delta async for delta in self._llm().stream([])])
        # A maintenance page after leading blank lines or a BOM is still a page.
        for page in ("\n\n" + MAINTENANCE, "\ufeff" + MAINTENANCE):
            with _client_for(lambda request, page=page: httpx.Response(200, text=page)):
                with self.assertRaises(ProviderInvalidResponseError) as raised:
                    await self._llm().generate([])
                self.assertTrue(raised.exception.gateway_page)
                with self.assertRaises(ProviderInvalidResponseError) as streamed:
                    async for _ in self._llm().stream([]):
                        pass
                self.assertTrue(streamed.exception.gateway_page)
        # Non-HTML garbage is invalid but not a gateway page (stays charged).
        with _client_for(lambda request: httpx.Response(200, text="oops", headers=html_header)):
            with self.assertRaises(ProviderInvalidResponseError) as raised:
                await self._llm().generate([])
        self.assertEqual(("non_json_body", False), (raised.exception.reason, raised.exception.gateway_page))

    async def test_stream_accepts_data_lines_without_space_and_empty_answers(self):
        body = (
            'data:{"choices":[{"delta":{"content":"你"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"好"}}]}\n\n'
            "data: [DONE]\n\n"
        )
        handler = lambda request: httpx.Response(  # noqa: E731
            200, text=body, headers={"content-type": "text/event-stream"}
        )
        with _client_for(handler):
            chunks = [delta async for delta in self._llm().stream([])]
        self.assertEqual(["你", "好"], chunks)
        # A real model that returned nothing is still a (valid) empty answer.
        with _client_for(lambda request: httpx.Response(200, text="data: [DONE]\n\n")):
            self.assertEqual([], [delta async for delta in self._llm().stream([])])

    async def test_generate_rejects_error_bodies_and_keeps_valid_ones(self):
        with _client_for(lambda request: httpx.Response(200, json={"error": {"message": "x"}})):
            with self.assertRaises(ProviderInvalidResponseError) as raised:
                await self._llm().generate([])
        self.assertEqual("error_body", raised.exception.reason)
        ok = {"choices": [{"message": {"content": "答"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 1}}
        with _client_for(lambda request: httpx.Response(200, json=ok)):
            result = await self._llm().generate([])
        self.assertEqual(("答", 3, 1), (result.content, result.token_in, result.token_out))

    async def test_embedding_rejects_maintenance_page_and_error_body(self):
        embedder = OpenAICompatibleEmbedding("https://gateway.test/v1", "k", "e")
        with _client_for(lambda request: httpx.Response(200, text=MAINTENANCE)):
            with self.assertRaises(ProviderInvalidResponseError) as page:
                await embedder.embed(["a"])
        self.assertTrue(page.exception.gateway_page)
        with _client_for(lambda request: httpx.Response(200, json={"error": "busy"})):
            with self.assertRaises(ProviderInvalidResponseError) as body:
                await embedder.embed(["a"])
        self.assertEqual("error_body", body.exception.reason)


class FailureBillingRuleTest(unittest.IsolatedAsyncioTestCase):
    def test_only_provable_non_billing_is_unbilled(self):
        self.assertEqual("http_429", unbilled_failure_reason(_status_error(429)))
        self.assertEqual("http_401", unbilled_failure_reason(_status_error(401)))
        self.assertEqual(
            "gateway_page",
            unbilled_failure_reason(ProviderInvalidResponseError("p", gateway_page=True)),
        )
        self.assertEqual("circuit_open", unbilled_failure_reason(ProviderCircuitOpenError()))
        self.assertEqual("not_sent", unbilled_failure_reason(ProviderRequestNotSentError("x")))
        budget = ModelBudgetExceededError(
            budget_date=date(2026, 9, 23),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.1"),
        )
        self.assertEqual("not_sent", unbilled_failure_reason(budget))
        for status in (400, 403, 404, 413, 422):
            with self.subTest(status=status):
                self.assertEqual(f"http_{status}", unbilled_failure_reason(_status_error(status)))
        for charged in (
            _status_error(502),
            _status_error(500),
            _status_error(408),
            _status_error(409),
            _status_error(499),
            httpx.ConnectError("no proof the request was not sent"),
            httpx.ReadTimeout("t"),
            ProviderInvalidResponseError("empty_stream"),
            RuntimeError("anything else"),
        ):
            with self.subTest(type(charged).__name__):
                self.assertIsNone(unbilled_failure_reason(charged))

    async def test_retry_history_decides_the_whole_logical_call(self):
        async def run(errors):
            queue = list(errors)

            async def operation():
                raise queue.pop(0)

            try:
                await retry_async(
                    operation, policy=RetryPolicy(attempts=len(errors), base_seconds=0, max_seconds=0)
                )
            except BaseException as exc:  # noqa: BLE001
                return exc
            raise AssertionError("expected failure")

        # A 502 that may have been billed upstream keeps the call charged even
        # though the final attempt was a plain 429 refusal.
        self.assertIsNone(unbilled_failure_reason(await run([_status_error(502), _status_error(429)])))
        page = ProviderInvalidResponseError("gateway_html_page", gateway_page=True)
        self.assertEqual(
            "gateway_page",
            unbilled_failure_reason(
                await run([ProviderInvalidResponseError("gateway_html_page", gateway_page=True), page])
            ),
        )

    def test_gateway_page_is_retryable_like_an_unavailable_provider(self):
        self.assertTrue(is_retryable_provider_error(ProviderInvalidResponseError("p", gateway_page=True)))
        self.assertFalse(is_retryable_provider_error(ProviderInvalidResponseError("empty_stream")))


class _Store:
    async def before_call(self, route: str) -> str:
        return "closed"

    async def record_success(self, route: str) -> None:
        return None

    async def record_failure(self, route: str):
        return None


class _FailingLLM:
    def __init__(self, exc_factory, *, emit_first: bool = False) -> None:
        self.exc_factory = exc_factory
        self.emit_first = emit_first
        self.calls = 0

    async def generate(self, messages, **kwargs):
        self.calls += 1
        raise self.exc_factory()

    async def stream(self, messages, **kwargs):
        self.calls += 1
        if self.emit_first:
            yield "partial"
        raise self.exc_factory()


class GatewayFailureSettlementTest(unittest.IsolatedAsyncioTestCase):
    async def _settle(self, delegate, *, streaming: bool):
        wrapper = BudgetedLLM(
            ResilientLLM(
                delegate,
                provider="openai",
                model="m",
                purpose="chat",
                store=_Store(),
                policy=RetryPolicy(attempts=2, base_seconds=0.0, max_seconds=0.0),
            ),
            runtime_settings={
                "llm_pricing_mode": "custom",
                "llm_input_cost_per_million": 1,
                "llm_output_cost_per_million": 2,
            },
            provider="openai",
            model="m",
            purpose="chat",
        )
        with (
            patch("app.observability.budget.reserve_model_cost", new=AsyncMock(return_value=_reservation())),
            patch("app.observability.budget.settle_model_cost", new=AsyncMock(return_value=Decimal("0"))) as settle,
        ):
            with self.assertRaises(Exception):
                if streaming:
                    async for _ in wrapper.stream([]):
                        pass
                else:
                    await wrapper.generate([])
        settle.assert_awaited_once()
        return settle.await_args.kwargs

    async def test_maintenance_page_and_refusals_settle_at_zero_with_reason(self):
        for streaming in (False, True):
            for factory, reason in (
                (lambda: ProviderInvalidResponseError("gateway_html_page", gateway_page=True), "gateway_page"),
                (lambda: _status_error(429), "http_429"),
            ):
                with self.subTest(streaming=streaming, reason=reason):
                    kwargs = await self._settle(_FailingLLM(factory), streaming=streaming)
                    self.assertFalse(kwargs["charge_full"])
                    self.assertTrue(kwargs["unbilled"])
                    self.assertEqual((0, 0), (kwargs["token_in"], kwargs["token_out"]))
                    self.assertEqual(f"provider_not_billed:{reason}", kwargs["reason"])

    async def test_ambiguous_failures_and_partial_streams_stay_charged(self):
        kwargs = await self._settle(_FailingLLM(lambda: _status_error(502)), streaming=False)
        self.assertTrue(kwargs["charge_full"])
        self.assertFalse(kwargs["unbilled"])
        self.assertEqual("provider_error:HTTPStatusError", kwargs["reason"])
        # Text already reached the caller: always charged, whatever came next.
        kwargs = await self._settle(
            _FailingLLM(lambda: _status_error(429), emit_first=True), streaming=True
        )
        self.assertTrue(kwargs["charge_full"])

    async def test_release_failure_does_not_mask_the_provider_error(self):
        gateway = ProviderGateway()
        with patch(
            "app.observability.budget.settle_model_cost", new=AsyncMock(side_effect=RuntimeError("db"))
        ):
            await gateway.settle_failure(
                _reservation(), _status_error(429), reason="provider_error:x", session_factory=lambda: None
            )


class _SettleSession:
    def __init__(self, entry) -> None:
        self.entry = entry

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def begin(self):
        return self

    async def scalar(self, statement):
        return self.entry


class LedgerUnbilledSettlementTest(unittest.IsolatedAsyncioTestCase):
    async def test_unbilled_failure_costs_zero_even_on_a_per_request_route(self):
        """Review P3: a refused call on a per-request route was charged its
        request price by the release path, while the meter recorded zero."""

        from app.observability.budget import settle_model_cost

        for unbilled, expected in ((True, Decimal("0")), (False, Decimal("0.05"))):
            with self.subTest(unbilled=unbilled):
                entry = SimpleNamespace(
                    status="reserved", reserved_cost=Decimal("0.2"), workspace_id=None, user_id=None
                )
                bucket = SimpleNamespace(reserved_cost=Decimal("0.2"), spent_cost=Decimal("0"))
                reservation = CostReservation(
                    entry_id=uuid.uuid4(),
                    budget_date=date(2026, 9, 23),
                    reserved_cost=Decimal("0.2"),
                    input_price=Decimal("0"),
                    output_price=Decimal("0"),
                    request_price=Decimal("0.05"),
                    billing_mode="per_request",
                )
                with patch(
                    "app.observability.budget._lock_existing_bucket", new=AsyncMock(return_value=bucket)
                ):
                    actual = await settle_model_cost(
                        reservation,
                        token_in=0,
                        token_out=0,
                        unbilled=unbilled,
                        reason="provider_not_billed:http_429" if unbilled else None,
                        session_factory=lambda entry=entry: _SettleSession(entry),
                    )
                self.assertEqual(expected, actual)
                self.assertEqual(expected, bucket.spent_cost)
                self.assertEqual(Decimal("0"), bucket.reserved_cost)
                self.assertEqual("settled", entry.status)


class RetrievalDebugProviderFailureTest(unittest.IsolatedAsyncioTestCase):
    async def test_embedding_outage_is_a_readable_503(self):
        context = AuthContext(
            user=SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False),
            demo_session_id=None,
            expires_at=None,
        )
        for exc in (
            _status_error(502),
            httpx.ReadTimeout("t"),
            ProviderInvalidResponseError("gateway_html_page", gateway_page=True),
            ProviderCircuitOpenError(),
        ):
            with self.subTest(type(exc).__name__):
                with (
                    patch("app.api.v1.retrieval_debug.require_kb_ai_consume", new=AsyncMock()),
                    patch("app.api.v1.retrieval_debug.preflight_user_budget", new=AsyncMock()),
                    patch("app.api.v1.retrieval_debug.retrieve", new=AsyncMock(side_effect=exc)),
                ):
                    with self.assertRaises(HTTPException) as raised:
                        await retrieval_debug(
                            uuid.uuid4(), RetrievalDebugRequest(query="差旅"), context=context, db=SimpleNamespace()
                        )
                self.assertEqual(503, raised.exception.status_code)
                self.assertEqual("retrieval_provider_unavailable", raised.exception.detail["code"])

    def test_rejected_credentials_and_budget_are_not_reported_as_an_outage(self):
        from app.api.v1.retrieval_debug import provider_failure_error

        for status in (401, 403):
            error = provider_failure_error(_status_error(status), action="检索调试")
            self.assertEqual(422, error.status_code)
            self.assertEqual("retrieval_provider_credentials_rejected", error.detail["code"])
        budget = ModelBudgetExceededError(
            budget_date=date(2026, 9, 23),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.1"),
        )
        self.assertEqual(429, provider_failure_error(budget, action="试问检索").status_code)
        self.assertEqual(
            503, provider_failure_error(ProviderRequestNotSentError("x"), action="检索调试").status_code
        )
        self.assertIsNone(provider_failure_error(ValueError("not a provider failure"), action="x"))


if __name__ == "__main__":
    unittest.main()
