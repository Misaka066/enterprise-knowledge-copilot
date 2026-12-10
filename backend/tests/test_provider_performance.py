"""Provider 性能合同回归：仅内存流、虚拟时钟及 MockTransport，无真实模型调用。"""

import asyncio
import json
from dataclasses import asdict
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.observability import execution_meter
from app.observability.budget import BudgetedLLM
from app.observability.execution_meter import (
    ExecutionMeter,
    ExecutionMeterSummary,
    InvocationRecord,
    MeteredLLM,
    use_execution_meter,
)
from app.providers import base, openai_compatible
from app.providers.base import LLMResult, collect_stream_usage, report_stream_usage
from app.providers.gateway import ProviderGateway
from app.providers.ollama import OllamaLLM
from app.providers.resilience import ResilientLLM, RetryPolicy


@pytest.fixture
def clock(monkeypatch):
    value = SimpleNamespace(now=10.0)
    monkeypatch.setattr(base, "time", SimpleNamespace(perf_counter=lambda: value.now))
    monkeypatch.setattr(execution_meter, "log_event", Mock())
    return value


class _Stream:
    def __init__(self, clock, *, token_out=9, steps=None, error=None, report_before_error=False):
        self.clock = clock
        self.token_out = token_out
        self.steps = steps if steps is not None else [(0.25, "first"), (0.5, "last")]
        self.error = error
        self.report_before_error = report_before_error
        self.calls = 0
        self.closed = False

    async def stream(self, messages, **kwargs):
        self.calls += 1
        try:
            for delay, delta in self.steps:
                self.clock.now += delay
                yield delta
            # Usage-only events / EOF / cleanup are not the last text delta.
            self.clock.now += 8
            if self.token_out is not None and (self.error is None or self.report_before_error):
                report_stream_usage(token_in=100, token_out=self.token_out, cache_read_tokens=64)
            if self.error is not None:
                raise self.error
        finally:
            self.closed = True


async def _consume(provider):
    return [part async for part in provider.stream([])]


@pytest.mark.asyncio
async def test_dispatch_to_nonempty_delta_and_token_minus_one_reach_record_summary_log(clock):
    raw = _Stream(clock, steps=[(0.125, ""), (0.125, " "), (0.25, ""), (0.25, "many tokens")])
    with use_execution_meter() as meter:
        assert await _consume(MeteredLLM(raw, purpose="generation")) == ["", " ", "", "many tokens"]
    record = meter.records[0]
    assert record.provider_ttft_ms == 250
    assert record.provider_output_span_ms == 500
    assert record.provider_tpot_ms == 62.5  # 500 / (9 - 1), not / 9 or / chunks.
    assert record.provider_token_out == record.token_out == 9
    assert record.usage_source == "provider_reported"
    assert record.provider_ttft_reason == record.provider_tpot_reason == "measured"
    assert record.provider_timing_basis == "client_observed_stream_v1"
    assert raw.calls == 1 and raw.closed
    summary = meter.summary()
    assert summary.provider_ttft_ms == 250
    assert summary.provider_tpot_ms == 62.5
    assert summary.provider_token_out == 9
    assert summary.provider_output_span_ms == 500
    assert summary.provider_timing_basis == "client_observed_stream_summary_v1"
    assert execution_meter.log_event.call_args.kwargs["provider_tpot_ms"] == 62.5
    assert json.loads(json.dumps(asdict(record)))["provider_tpot_ms"] == 62.5


@pytest.mark.asyncio
@pytest.mark.parametrize("tokens,reason,source", [
    (None, "usage_not_reported", "local_estimate"),
    (0, "insufficient_output_tokens", "provider_reported"),
    (1, "insufficient_output_tokens", "provider_reported"),
])
async def test_tpot_never_uses_estimated_or_insufficient_tokens(clock, tokens, reason, source):
    with use_execution_meter() as meter:
        await _consume(MeteredLLM(_Stream(clock, token_out=tokens), purpose="generation"))
    record = meter.records[0]
    assert record.provider_ttft_ms == 250  # TTFT does not need usage.
    assert record.provider_output_span_ms == 500
    assert record.provider_tpot_ms is None
    assert record.provider_token_out == tokens
    assert record.provider_tpot_reason == reason
    assert record.usage_source == source
    assert meter.summary().provider_tpot_ms is None
    assert meter.summary().provider_tpot_reason == reason
    if tokens is None:
        assert record.token_out > 1  # Existing local billing estimate is preserved.


@pytest.mark.asyncio
async def test_no_nonempty_delta_leaves_timing_unknown(clock):
    with use_execution_meter() as meter:
        await _consume(MeteredLLM(_Stream(clock, steps=[(0.25, "")]), purpose="generation"))
    record = meter.records[0]
    assert record.provider_ttft_ms is record.provider_output_span_ms is record.provider_tpot_ms is None
    assert record.provider_ttft_reason == record.provider_tpot_reason == "no_nonempty_delta"


@pytest.mark.asyncio
async def test_one_delta_with_multiple_reported_tokens_has_zero_observed_span(clock):
    with use_execution_meter() as meter:
        await _consume(MeteredLLM(_Stream(clock, steps=[(0.25, "many tokens")]), purpose="generation"))
    record = meter.records[0]
    assert record.provider_ttft_ms == 250
    assert record.provider_output_span_ms == record.provider_tpot_ms == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_fallback", [False, True])
async def test_nonstream_and_locally_chunked_generate_stay_unknown(clock, stream_fallback):
    raw = SimpleNamespace(generate=AsyncMock(return_value=LLMResult("x" * 150, 100, 40)))
    with use_execution_meter() as meter:
        provider = MeteredLLM(raw, purpose="generation")
        if stream_fallback:
            assert "".join(await _consume(provider)) == "x" * 150
        else:
            assert (await provider.generate([])).content == "x" * 150
    record = meter.records[0]
    assert record.provider_ttft_ms is record.provider_tpot_ms is record.provider_token_out is None
    assert record.provider_ttft_reason == record.provider_tpot_reason == "non_streaming"
    assert meter.summary().provider_tpot_ms is None
    raw.generate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", [[], [(0.25, "partial")]])
async def test_failed_stream_invalidates_even_reported_usage_and_preserves_failure_cost(clock, steps):
    raw = _Stream(clock, steps=steps, error=RuntimeError("fixture"), report_before_error=True)
    with use_execution_meter() as meter:
        with pytest.raises(RuntimeError, match="fixture"):
            await _consume(MeteredLLM(raw, purpose="generation", estimated_cost=0.1))
    record = meter.records[0]
    assert record.provider_ttft_ms is record.provider_output_span_ms is record.provider_tpot_ms is None
    assert record.provider_token_out is None
    assert record.usage_source == "unknown"
    assert record.provider_ttft_reason == record.provider_tpot_reason == "stream_failed"
    assert record.status == "failed:RuntimeError" and record.cost == 0.1
    assert meter.summary().provider_ttft_ms is None
    assert raw.closed and raw.calls == 1


@pytest.mark.asyncio
async def test_early_close_is_incomplete_and_closes_provider(clock):
    raw = _Stream(clock)
    with use_execution_meter() as meter:
        stream = MeteredLLM(raw, purpose="generation", estimated_cost=0.1).stream([])
        assert await anext(stream) == "first"
        await stream.aclose()
    record = meter.records[0]
    assert record.provider_ttft_ms is record.provider_tpot_ms is None
    assert record.provider_ttft_reason == record.provider_tpot_reason == "stream_incomplete"
    assert record.status == "failed:GeneratorExit" and record.cost == 0.1
    assert raw.closed and meter.model_calls == 1


@pytest.mark.asyncio
async def test_task_cancellation_is_incomplete_and_settles_once(clock):
    entered = asyncio.Event()
    closed = asyncio.Event()

    async def stream(messages, **kwargs):
        try:
            yield "partial"
            entered.set()
            await asyncio.Future()
        finally:
            closed.set()

    gateway = ProviderGateway()
    gateway.reserve = AsyncMock(return_value=object())
    gateway.settle_failure = AsyncMock()
    gateway.settle = AsyncMock()
    with use_execution_meter() as meter:
        provider = _budgeted(MeteredLLM(SimpleNamespace(stream=stream), purpose="generation"), gateway)
        task = asyncio.create_task(_consume(provider))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed.is_set()
    assert meter.records[0].provider_ttft_reason == "stream_incomplete"
    assert meter.records[0].provider_tpot_ms is None
    assert meter.records[0].status == "failed:CancelledError"
    gateway.reserve.assert_awaited_once()
    gateway.settle_failure.assert_awaited_once()
    gateway.settle.assert_not_awaited()


def _budgeted(delegate, gateway):
    return BudgetedLLM(
        delegate, runtime_settings={}, provider="fixture", model="fixture", purpose="generation",
        gateway=gateway, session_factory=lambda: None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("outer_meter", [False, True])
async def test_gateway_nesting_excludes_budget_and_settlement_waits(clock, outer_meter):
    raw = _Stream(clock)
    gateway = ProviderGateway()

    async def reserve(**kwargs):
        clock.now += 16
        return object()

    async def settle(*args, **kwargs):
        clock.now += 32

    gateway.reserve = AsyncMock(side_effect=reserve)
    gateway.settle = AsyncMock(side_effect=settle)
    with use_execution_meter() as meter:
        if outer_meter:
            provider = MeteredLLM(_budgeted(raw, gateway), purpose="generation")
        else:  # Registry's production order: budget -> resilience -> meter -> raw provider.
            provider = _budgeted(MeteredLLM(raw, purpose="generation"), gateway)
        assert await _consume(provider) == ["first", "last"]
    assert meter.records[0].provider_ttft_ms == 250
    assert meter.records[0].provider_tpot_ms == 62.5
    result = gateway.settle.await_args.kwargs["result"]
    assert result.raw["provider_ttft_ms"] == 250
    assert result.raw["provider_tpot_ms"] == 62.5
    assert result.raw["usage_source"] == "provider_reported"
    assert result.raw["usage_estimated"] is False
    assert result.cache_read_tokens == 64
    gateway.reserve.assert_awaited_once()
    gateway.settle.assert_awaited_once()
    assert len(meter.records) == raw.calls == 1


@pytest.mark.asyncio
async def test_gateway_without_meter_keeps_local_estimate_separate(clock):
    gateway = ProviderGateway()
    gateway.reserve = AsyncMock(return_value=object())
    gateway.settle = AsyncMock()
    raw = _Stream(clock, token_out=None)
    with collect_stream_usage() as usage:
        assert await _consume(_budgeted(raw, gateway)) == ["first", "last"]
    result = gateway.settle.await_args.kwargs["result"]
    assert result.token_out > 0
    assert result.raw["usage_estimated"] is True
    assert result.raw["usage_source"] == "local_estimate"
    assert result.raw["provider_token_out"] is None
    assert result.raw["provider_tpot_ms"] is None
    assert gateway.settle.await_args.kwargs["reason"] == "stream_usage_estimated"
    assert usage.reported is False
    assert usage.performance.provider_tpot_reason == "usage_not_reported"
    assert raw.calls == 1


@pytest.mark.asyncio
async def test_retry_preserves_attempts_and_does_not_treat_partial_coverage_as_complete(clock):
    raw = _Stream(clock)
    calls = 0

    async def stream(messages, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            clock.now += 4
            raise httpx.ConnectError("fixture")
        async for delta in raw.stream(messages, **kwargs):
            yield delta

    store = SimpleNamespace(
        before_call=AsyncMock(return_value="closed"), record_success=AsyncMock(),
        record_failure=AsyncMock(),
    )
    gateway = ProviderGateway()
    gateway.reserve = AsyncMock(return_value=object())
    gateway.settle = AsyncMock()
    with use_execution_meter() as meter:
        provider = _budgeted(ResilientLLM(
            MeteredLLM(SimpleNamespace(stream=stream), purpose="generation", estimated_cost=0.1),
            provider="fixture", model="fixture", purpose="generation", store=store,
            policy=RetryPolicy(attempts=2, base_seconds=0, max_seconds=0),
        ), gateway)
        assert await _consume(provider) == ["first", "last"]
    assert [record.attempt for record in meter.records] == [1, 2]
    assert meter.records[0].provider_ttft_ms is None
    assert meter.records[1].provider_ttft_ms == 250
    assert meter.records[1].provider_tpot_ms == 62.5
    assert meter.summary().provider_ttft_ms is meter.summary().provider_tpot_ms is None
    assert meter.summary().provider_tpot_reason == "mixed"
    assert meter.model_calls == calls == 2
    gateway.reserve.assert_awaited_once()
    gateway.settle.assert_awaited_once()


@pytest.mark.asyncio
async def test_child_task_cannot_publish_usage_or_performance_into_parent(clock):
    with collect_stream_usage() as parent:
        with use_execution_meter() as meter:
            await asyncio.create_task(_consume(MeteredLLM(_Stream(clock), purpose="generation")))
    assert parent.reported is False and parent.performance is None
    assert meter.records[0].provider_token_out == 9


@pytest.mark.asyncio
async def test_summary_weights_tpot_by_token_intervals_and_ignores_non_llm_calls(clock):
    with use_execution_meter() as meter:
        await _consume(MeteredLLM(_Stream(clock), purpose="generation"))
        await _consume(MeteredLLM(
            _Stream(clock, token_out=3, steps=[(0.5, "a"), (1, "b")]), purpose="verifier"
        ))
        meter.finish("embedding", meter.begin(), capability="embedding")
    summary = meter.summary()
    assert summary.model_calls == 3
    assert summary.provider_ttft_ms == 375
    assert summary.provider_output_span_ms == 1500
    assert summary.provider_token_out == 12
    assert summary.provider_tpot_ms == 150  # 1500 / ((9 - 1) + (3 - 1))
    assert summary.provider_tpot_reason == "measured"


def test_old_dataclass_constructors_and_old_finish_contract_remain_valid():
    assert InvocationRecord("generation", 5).provider_ttft_ms is None
    assert ExecutionMeterSummary(0, 7, {}, 0, 0, 0, 0, None, None).provider_tpot_ms is None
    meter = ExecutionMeter()
    meter.finish("old_caller", meter.begin())
    assert meter.records[0].provider_tpot_reason == "not_measured"
    assert meter.summary().provider_tpot_reason == "no_llm_calls"
    assert base.StreamUsage(1, 2, 0, 0, True).performance is None


@pytest.mark.asyncio
async def test_real_adapter_sse_contract_with_mock_transport(clock, monkeypatch):
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for delay, event in [
                (0.125, {"choices": [{"delta": {"role": "assistant"}}]}),
                (0.125, {"choices": [{"delta": {"content": "hello"}}]}),
                (0.5, {"choices": [{"delta": {"content": " world"}}]}),
                (8, {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 9}}),
            ]:
                clock.now += delay
                yield f"data: {json.dumps(event)}\n\n".encode()
            yield b"data: [DONE]\n\n"

    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, stream=Body())

    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", partial(
        httpx.AsyncClient, transport=httpx.MockTransport(respond)
    ))
    llm = openai_compatible.OpenAICompatibleLLM("https://fixture.invalid/v1", "fixture", "fixture")
    with use_execution_meter() as meter:
        assert await _consume(MeteredLLM(llm, purpose="generation")) == ["hello", " world"]
    assert meter.records[0].provider_ttft_ms == 250
    assert meter.records[0].provider_tpot_ms == 62.5
    assert len(requests) == 1 and requests[0]["stream"] is True


def _wire_adapter(monkeypatch, clock, adapter, events):
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for delay, wire in events:
                clock.now += delay
                yield wire.encode()

    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, stream=Body())

    monkeypatch.setattr(httpx, "AsyncClient", partial(
        httpx.AsyncClient, transport=httpx.MockTransport(respond)
    ))
    monkeypatch.setattr(openai_compatible, "_NO_STREAM_USAGE", set())
    llm = (
        openai_compatible.OpenAICompatibleLLM("https://fixture.invalid/v1", "fixture", "fixture")
        if adapter == "openai" else OllamaLLM("https://fixture.invalid", "fixture")
    )
    return llm, requests


async def _wire_metered(llm):
    gateway = ProviderGateway()
    gateway.reserve = AsyncMock(return_value=object())
    gateway.settle = AsyncMock()
    gateway.settle_failure = AsyncMock()
    with collect_stream_usage() as usage, use_execution_meter() as meter:
        parts = await _consume(_budgeted(MeteredLLM(llm, purpose="generation"), gateway))
    gateway.reserve.assert_awaited_once()
    gateway.settle.assert_awaited_once()
    gateway.settle_failure.assert_not_awaited()
    assert len(meter.records) == 1
    # Protocol evidence affects performance only; preserve existing output / billing status.
    assert meter.records[0].status == "completed"
    return parts, usage, meter, gateway.settle.await_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["openai", "ollama"])
async def test_adapter_json_fallback_is_not_a_real_stream(clock, monkeypatch, adapter):
    body = (
        {"choices": [{"message": {"content": "hello world"}}],
         "usage": {"prompt_tokens": 10, "completion_tokens": 9}}
        if adapter == "openai" else
        {"message": {"content": "hello world"}, "done": True, "eval_count": 9}
    )
    llm, requests = _wire_adapter(monkeypatch, clock, adapter, [(0.25, json.dumps(body))])
    parts, usage, meter, settlement = await _wire_metered(llm)
    record = meter.records[0]
    assert parts == ["hello world"]
    assert record.provider_ttft_ms is record.provider_tpot_ms is None
    assert record.provider_output_span_ms is record.provider_token_out is None
    assert record.provider_ttft_reason == record.provider_tpot_reason == "non_streaming"
    assert usage.stream_state.kind == "json" and usage.stream_state.completed is True
    assert usage.reported is (adapter == "openai")
    assert settlement["result"].raw["usage_estimated"] is (adapter == "ollama")
    assert settlement["reason"] == (None if adapter == "openai" else "stream_usage_estimated")
    if adapter == "openai":
        assert record.token_out == settlement["result"].token_out == 9
    assert meter.summary().provider_ttft_ms is meter.summary().provider_tpot_ms is None
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["done", "eof", "partial_json"])
async def test_adapter_sse_requires_done_even_after_finish_reason_and_usage(clock, monkeypatch, ending):
    events = [
        (0.25, 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'),
        (0.5, 'data: {"choices":[{"delta":{"content":" world"}}]}\n\n'),
        (1, 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'),
        (4, 'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":9}}\n\n'),
    ]
    if ending == "done":
        events.append((8, "data: [DONE]\n\n"))
    elif ending == "partial_json":
        events.append((8, 'data: {"choices":'))
    llm, requests = _wire_adapter(monkeypatch, clock, "openai", events)
    parts, usage, meter, settlement = await _wire_metered(llm)
    record = meter.records[0]
    assert parts == ["hello", " world"]
    assert usage.stream_state.kind == "sse"
    assert usage.stream_state.completed is (ending == "done")
    assert record.token_out == settlement["result"].token_out == 9
    assert record.usage_source == "provider_reported" and settlement["reason"] is None
    if ending == "done":
        assert record.provider_ttft_ms == 250
        assert record.provider_tpot_ms == 62.5
    else:
        assert record.provider_ttft_ms is record.provider_output_span_ms is None
        assert record.provider_tpot_ms is record.provider_token_out is None
        assert record.provider_ttft_reason == record.provider_tpot_reason == "stream_incomplete"
        assert meter.summary().provider_ttft_ms is meter.summary().provider_tpot_ms is None
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["done", "eof", "partial_json"])
async def test_adapter_ollama_requires_done_true_without_changing_usage(clock, monkeypatch, ending):
    events = [
        (0.25, '{"message":{"content":"hello"},"done":false}\n'),
        (0.5, '{"message":{"content":" world"},"done":false}\n'),
    ]
    if ending == "done":
        events.append((8, '{"message":{"content":""},"done":true,"eval_count":9}\n'))
    elif ending == "partial_json":
        events.append((8, '{"message":'))
    llm, requests = _wire_adapter(monkeypatch, clock, "ollama", events)
    parts, usage, meter, settlement = await _wire_metered(llm)
    record = meter.records[0]
    assert parts == ["hello", " world"]
    assert usage.stream_state.kind == "ndjson"
    assert usage.stream_state.completed is (ending == "done")
    assert usage.reported is False  # Ollama has not reported billing usage in this adapter.
    assert record.usage_source == "local_estimate"
    assert settlement["reason"] == "stream_usage_estimated"
    assert record.token_out == settlement["result"].token_out > 0
    assert record.provider_tpot_ms is record.provider_token_out is None
    if ending == "done":
        assert record.provider_ttft_ms == 250
        assert record.provider_output_span_ms == 500
        assert record.provider_tpot_reason == "usage_not_reported"
    else:
        assert record.provider_ttft_ms is record.provider_output_span_ms is None
        assert record.provider_ttft_reason == record.provider_tpot_reason == "stream_incomplete"
    assert len(requests) == 1
