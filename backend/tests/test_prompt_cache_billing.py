"""Streamed calls bill the provider's reported usage, and cached input its own price.

The streaming provider asks for the final usage event
(``stream_options.include_usage``) and hands it to the ledger and the
execution meter; without it they keep the local estimate. Cached input tokens
stay inside ``token_in`` and are priced separately when the quote has cache
prices.
"""

import asyncio
import json
import uuid
from datetime import date
from decimal import Decimal
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.observability.budget import (
    BudgetedLLM,
    CostReservation,
    estimate_actual_cost,
    provider_request_fingerprint,
    resolve_runtime_pricing,
)
from app.observability.execution_meter import InvocationPricing, MeteredLLM, use_execution_meter
from app.providers import openai_compatible
from app.providers.base import collect_stream_usage, report_stream_usage
from app.schemas.model_price import ManualModelPriceCreate
from app.services import model_price_service
from app.services.model_price_service import _fingerprint, approve_quote, quote_to_runtime

URL = "https://fixture.invalid/v1"


def _sse(*events: dict) -> str:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"


def _mock_http(monkeypatch, respond) -> list[dict]:
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return respond(payloads[-1])

    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", partial(
        httpx.AsyncClient, transport=httpx.MockTransport(handler)
    ))
    monkeypatch.setattr(openai_compatible, "_NO_STREAM_USAGE", set())
    return payloads


def test_usage_counts_reads_the_cache_fields_relays_use():
    counts = openai_compatible.usage_counts
    assert counts({"prompt_tokens": 913, "completion_tokens": 19,
                   "prompt_tokens_details": {"cached_tokens": 512}}) == (913, 19, 512, 0)
    assert counts({"prompt_tokens": 100, "completion_tokens": 5,
                   "prompt_cache_hit_tokens": 64, "prompt_cache_miss_tokens": 36}) == (100, 5, 64, 0)
    assert counts({"prompt_tokens": 100, "completion_tokens": 5,
                   "prompt_tokens_details": {"cache_creation_tokens": 80}}) == (100, 5, 0, 80)
    # Cached parts reported outside prompt_tokens never leave a negative remainder.
    assert counts({"prompt_tokens": 10, "completion_tokens": 1,
                   "cache_read_input_tokens": 30}) == (30, 1, 30, 0)
    assert counts(None) == (0, 0, 0, 0)
    assert counts({"prompt_tokens": "x"}) == (0, 0, 0, 0)


def test_non_stream_result_carries_cache_counts():
    result = openai_compatible._chat_result({
        "choices": [{"message": {"content": "ok"}}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 3,
                  "prompt_tokens_details": {"cached_tokens": 32}},
    })
    assert (result.token_in, result.token_out, result.cache_read_tokens) == (50, 3, 32)


@pytest.mark.asyncio
async def test_stream_asks_for_usage_and_reports_it(monkeypatch):
    payloads = _mock_http(monkeypatch, lambda payload: httpx.Response(200, text=_sse(
        {"choices": [{"delta": {"content": "O"}}]},
        {"choices": [{"delta": {"content": "K"}}]},
        {"choices": [], "usage": {"prompt_tokens": 913, "completion_tokens": 18,
                                  "completion_tokens_details": {"reasoning_tokens": 16},
                                  "prompt_tokens_details": {"cached_tokens": 512}}},
    )))
    llm = openai_compatible.OpenAICompatibleLLM(URL, "fixture-key", "fixture-model")
    with collect_stream_usage() as usage:
        parts = [part async for part in llm.stream([{"role": "user", "content": "hi"}])]

    assert parts == ["O", "K"]
    assert payloads[0]["stream_options"] == {"include_usage": True}
    assert (usage.reported, usage.token_in, usage.token_out, usage.cache_read_tokens) == (True, 913, 18, 512)


@pytest.mark.asyncio
async def test_stream_without_usage_reports_nothing(monkeypatch):
    _mock_http(monkeypatch, lambda payload: httpx.Response(
        200, text=_sse({"choices": [{"delta": {"content": "OK"}}]})
    ))
    llm = openai_compatible.OpenAICompatibleLLM(URL, "fixture-key", "fixture-model")
    with collect_stream_usage() as usage:
        assert [part async for part in llm.stream([])] == ["OK"]
    assert usage.reported is False


@pytest.mark.asyncio
async def test_a_relay_rejecting_stream_options_is_asked_again_without_it(monkeypatch):
    def respond(payload):
        if "stream_options" in payload:
            return httpx.Response(400, json={"error": {"message": "Unrecognized field: stream_options"}})
        return httpx.Response(200, text=_sse({"choices": [{"delta": {"content": "OK"}}]}))

    payloads = _mock_http(monkeypatch, respond)
    llm = openai_compatible.OpenAICompatibleLLM(URL, "fixture-key", "fixture-model")
    assert [part async for part in llm.stream([])] == ["OK"]
    assert [part async for part in llm.stream([])] == ["OK"]
    # The rejection is remembered: the second stream goes out without the option.
    assert ["stream_options" in payload for payload in payloads] == [True, False, False]


@pytest.mark.asyncio
async def test_any_other_bad_request_is_not_retried(monkeypatch):
    payloads = _mock_http(monkeypatch, lambda payload: httpx.Response(
        400, json={"error": {"message": "context length exceeded"}}
    ))
    llm = openai_compatible.OpenAICompatibleLLM(URL, "fixture-key", "fixture-model")
    with pytest.raises(httpx.HTTPStatusError):
        [part async for part in llm.stream([])]
    assert len(payloads) == 1


@pytest.mark.asyncio
async def test_a_task_spawned_mid_stream_cannot_report_into_the_callers_sink():
    async def other_call():
        report_stream_usage(token_in=999, token_out=999)

    with collect_stream_usage() as usage:
        await asyncio.create_task(other_call())
    assert usage.reported is False


class _ReportingLLM:
    def __init__(self, *, report: bool) -> None:
        self.report = report

    async def stream(self, messages, **kwargs):
        yield "ok"
        if self.report:
            report_stream_usage(token_in=1003, token_out=81, cache_read_tokens=768)


def _reservation(**prices) -> CostReservation:
    return CostReservation(
        entry_id=uuid.uuid4(),
        budget_date=date(2026, 9, 24),
        reserved_cost=Decimal("0.01"),
        input_price=Decimal("1"),
        output_price=Decimal("2"),
        **prices,
    )


async def _settle_kwargs(delegate) -> dict:
    wrapper = BudgetedLLM(
        delegate,
        runtime_settings={"llm_pricing_mode": "custom", "llm_input_cost_per_million": 1,
                          "llm_output_cost_per_million": 2},
        provider="openai",
        model="fixture-model",
        purpose="chat",
    )
    with (
        patch("app.observability.budget.reserve_model_cost", new=AsyncMock(return_value=_reservation())),
        patch("app.observability.budget.settle_model_cost",
              new=AsyncMock(return_value=Decimal("0.00001"))) as settle,
    ):
        assert [chunk async for chunk in wrapper.stream([{"role": "user", "content": "hi"}])] == ["ok"]
    settle.assert_awaited_once()
    return settle.await_args.kwargs


@pytest.mark.asyncio
async def test_the_ledger_settles_a_stream_on_the_reported_usage():
    kwargs = await _settle_kwargs(_ReportingLLM(report=True))
    assert (kwargs["token_in"], kwargs["token_out"], kwargs["cache_read_tokens"]) == (1003, 81, 768)
    assert kwargs["charge_full"] is False
    assert kwargs["reason"] is None


@pytest.mark.asyncio
async def test_the_ledger_keeps_the_estimate_when_no_usage_arrives():
    kwargs = await _settle_kwargs(_ReportingLLM(report=False))
    assert kwargs["token_in"] > 0 and kwargs["token_out"] > 0
    assert kwargs["cache_read_tokens"] == 0
    assert kwargs["reason"] == "stream_usage_estimated"


@pytest.mark.asyncio
async def test_the_execution_meter_records_the_reported_usage():
    pricing = InvocationPricing(
        input_price=Decimal("1"), output_price=Decimal("2"), request_price=Decimal("0"),
        billing_mode="per_token", cost_basis="provider_price", cache_read_price=Decimal("0.1"),
    )
    provider = MeteredLLM(_ReportingLLM(report=True), purpose="chat", pricing=pricing,
                          provider="openai", model="fixture-model")
    with patch("app.observability.execution_meter.log_event"), use_execution_meter(call_limit=2) as meter:
        assert [chunk async for chunk in provider.stream([])] == ["ok"]
    record = meter.records[0]
    assert (record.token_in, record.token_out) == (1003, 81)
    # 235 uncached × 1 + 768 cached × 0.1 + 81 output × 2, per million.
    assert record.cost == pytest.approx((235 + 76.8 + 162) / 1_000_000)


def test_cached_tokens_bill_at_the_cache_price_or_else_as_input():
    base = estimate_actual_cost(1000, 100, Decimal("0.9"), Decimal("3.15"))
    assert base == estimate_actual_cost(1000, 100, Decimal("0.9"), Decimal("3.15"), cache_read_tokens=768)
    priced = estimate_actual_cost(
        1000, 100, Decimal("0.9"), Decimal("3.15"),
        cache_read_tokens=768, cache_read_price=Decimal("0.18"),
        cache_write_tokens=32, cache_write_price=Decimal("1.2"),
    )
    expected = (Decimal(200) * Decimal("0.9") + Decimal(768) * Decimal("0.18")
                + Decimal(32) * Decimal("1.2") + Decimal(100) * Decimal("3.15")) / 1_000_000
    assert priced == expected.quantize(priced)
    assert priced < base


def test_quote_cache_prices_reach_runtime_pricing():
    connection_id = uuid.uuid4()
    quote = SimpleNamespace(
        id=uuid.uuid4(), billing_mode="per_token", cost_basis="provider_price",
        input_price_usd=Decimal("0.9"), output_price_usd=Decimal("3.15"), request_price_usd=None,
        cache_read_price_usd=Decimal("0.18"), cache_write_price_usd=None,
    )
    runtime = {"llm_connection_id": str(connection_id),
               "approved_price_quotes": {f"{connection_id}:llm:glm-5.2": quote_to_runtime(quote)}}
    pricing = resolve_runtime_pricing(runtime, "openai", "glm-5.2", "chat")
    assert pricing["cache_read_price"] == Decimal("0.1800000000")
    assert pricing["cache_write_price"] is None


def test_request_fingerprints_without_cache_prices_are_unchanged():
    pricing = {"price_quote_id": None, "billing_mode": "per_token", "input_price": Decimal("1"),
               "output_price": Decimal("2"), "request_price": Decimal("0")}
    common = dict(workspace_id=None, user_id=None, purpose="chat", provider="openai",
                  model="m", payload={"messages": []}, max_output_tokens=10)
    before = provider_request_fingerprint(**common, pricing=pricing)
    assert before == provider_request_fingerprint(
        **common, pricing={**pricing, "cache_read_price": None, "cache_write_price": None}
    )
    assert before != provider_request_fingerprint(
        **common, pricing={**pricing, "cache_read_price": Decimal("0.1")}
    )


@pytest.mark.asyncio
async def test_manual_quote_fingerprint_is_unchanged_without_cache_prices():
    connection_id = uuid.uuid4()
    payload = ManualModelPriceCreate(
        provider_connection_id=connection_id, model="glm-5.2", capability="llm",
        source_input_price=Decimal("0.9"), source_output_price=Decimal("3.15"), source_ref="log",
    )
    legacy = _fingerprint({
        "connection_id": str(connection_id), "model": "glm-5.2", "capability": "llm",
        "billing_mode": "per_token", "currency": "USD", "input": "0.9", "output": "3.15",
        "request": "None", "ref": "log", "basis": "provider_price",
    })

    added = []

    class Session:
        async def get(self, model, key):
            return SimpleNamespace(id=key, capabilities=["llm"])

        async def scalar(self, statement):
            return None

        def add(self, row):
            added.append(row)

        async def flush(self):
            return None

    quote = await model_price_service.create_manual_quote(Session(), payload)
    assert quote.fingerprint == legacy
    with_cache = await model_price_service.create_manual_quote(
        Session(), payload.model_copy(update={"source_cache_read_price": Decimal("0.18")})
    )
    assert with_cache.fingerprint != legacy
    assert with_cache.source_cache_read_price == Decimal("0.18")


def test_cache_prices_need_per_token_billing():
    with pytest.raises(ValueError):
        ManualModelPriceCreate(
            provider_connection_id=uuid.uuid4(), model="m", capability="llm", billing_mode="per_request",
            source_request_price=Decimal("0.01"), source_cache_read_price=Decimal("0.1"),
        )


@pytest.mark.asyncio
async def test_approval_converts_cache_prices_to_usd():
    quote = SimpleNamespace(
        id=uuid.uuid4(), provider_connection_id=uuid.uuid4(), model="glm-5.2", capability="llm",
        status="candidate", source_currency="CNY", billing_mode="per_token",
        source_input_price=Decimal("1.4"), source_output_price=Decimal("4.4"), source_request_price=None,
        source_cache_read_price=Decimal("0.26"), source_cache_write_price=None,
    )

    class Session:
        async def scalar(self, statement):
            return None

        async def flush(self):
            return None

    await approve_quote(Session(), quote, actor_id=uuid.uuid4(), fx_rate_to_usd=Decimal("0.14"))
    assert quote.cache_read_price_usd == Decimal("0.26") * Decimal("0.14")
    assert quote.cache_write_price_usd is None
    assert quote.input_price_usd == Decimal("1.4") * Decimal("0.14")


def test_grok_reasoning_excluded_from_completion_is_billed_once():
    counts = openai_compatible.usage_counts
    raw = {'prompt_tokens': 221, 'completion_tokens': 1, 'total_tokens': 590,
           'prompt_tokens_details': {'cached_tokens': 192},
           'completion_tokens_details': {'reasoning_tokens': 368}}
    assert counts(raw) == (221, 369, 192, 0)
    assert counts({**raw, 'completion_tokens': 369}) == (221, 369, 192, 0)
    # Missing totals preserve the provider completion count, rather than adding
    # a reasoning subset to an already inclusive standard completion count.
    assert counts({'prompt_tokens': 10, 'completion_tokens': 30,
                   'completion_tokens_details': {'reasoning_tokens': 16}}) == (10, 30, 0, 0)
