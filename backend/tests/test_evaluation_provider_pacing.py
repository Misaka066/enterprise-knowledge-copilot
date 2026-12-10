"""Evaluation pacing must cover real HTTP attempts without sending test traffic."""

import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.evaluation.provider_pacing import EvaluationRequestPacer
from app.providers import openai_compatible


URL = "https://fixture.invalid/v1/chat/completions"


class Clock:
    now = 100.0

    def __call__(self):
        return self.now

    async def sleep(self, delay):
        self.now += delay


@pytest.mark.asyncio
async def test_candidate_stream_and_judge_share_pacing_but_scope_is_restored(monkeypatch):
    clock = Clock()
    pacer = EvaluationRequestPacer(
        {URL: {"fixture-model"}}, interval_seconds=15, cooldown_seconds=60,
        clock=clock, sleep=clock.sleep,
    )
    arrivals = []

    def respond(request):
        arrivals.append(clock())
        if json.loads(request.content)["stream"]:
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"OK"}}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", partial(
        client_type, transport=httpx.MockTransport(respond)
    ))
    candidate = openai_compatible.OpenAICompatibleLLM("https://fixture.invalid/v1", "fixture-key", "fixture-model")
    judge = openai_compatible.OpenAICompatibleLLM("https://fixture.invalid/v1", "fixture-key", "fixture-model")
    with openai_compatible.use_llm_http_hooks(pacer.hooks()):
        assert [part async for part in candidate.stream([])] == ["OK"]
        assert (await judge.generate([])).content == "OK"
        assert (await candidate.generate([])).content == "OK"
    await judge.generate([])
    assert arrivals == [100, 115, 130, 130]
    assert len(pacer.records) == 3
    assert pacer.wait_ms == 30_000
    assert all(row["http_status"] == 200 for row in pacer.records)


@pytest.mark.asyncio
async def test_429_cooldown_covers_next_attempt_and_error_diagnostics_hide_keys():
    clock = Clock()
    pacer = EvaluationRequestPacer(
        {URL: {"fixture-model"}}, interval_seconds=15, cooldown_seconds=60,
        secrets=("private-fixture-key",), clock=clock, sleep=clock.sleep,
    )
    request = httpx.Request("POST", URL, json={"model": "fixture-model"})
    await pacer.before_request(request)
    response = httpx.Response(429, request=request, json={"error": {
        "type": "rate_limit", "message": "retry later private-fixture-key sk-fixture-secret",
    }})
    await pacer.after_response(response)
    await pacer.before_request(httpx.Request("POST", URL, json={"model": "fixture-model"}))
    assert pacer.records[1]["started_after_ms"] == 60_000
    assert pacer.wait_ms == 60_000
    assert pacer.records[0]["retry_after"] is None
    serialized = json.dumps(pacer.records)
    assert "private-fixture-key" not in serialized and "sk-fixture-secret" not in serialized
    with pytest.raises(ValueError, match="model_route_mismatch"):
        await pacer.before_request(httpx.Request("POST", URL, json={"model": "unapproved-model"}))
    assert len(pacer.records) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("model,purpose,override,expected", [
    ("deepseek-v4-flash-0731", "router", None, {"type": "disabled"}),
    ("deepseek-v4-flash-0731", "verifier", None, {"type": "disabled"}),
    ("deepseek-v4-flash-0731", "eval_metric", None, {"type": "disabled"}),
    ("deepseek-v4-flash-0731", "query_rewrite", None, {"type": "disabled"}),
    ("deepseek-v4-flash-0731", "chat", None, None),
    ("fixture-model", "verifier", None, None),
    ("glm-5.2", "verifier", None, {"type": "disabled"}),
    ("GLM-5.2", "router", None, {"type": "disabled"}),
    ("glm-5", "eval_metric", None, {"type": "disabled"}),
    ("glm-5.2", "chat", None, None),
    ("glm-4.5", "verifier", None, None),
    ("glm-50", "verifier", None, None),
    ("deepseek-v4-flash-0731", "router", {"type": "enabled"}, {"type": "enabled"}),
])
async def test_structured_calls_disable_default_thinking_without_changing_model(
    monkeypatch, model, purpose, override, expected,
):
    from app.providers.registry import _raw_llm

    payloads = []
    def respond(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"verdict":true}'}}]})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", partial(
        client_type, transport=httpx.MockTransport(respond)
    ))
    llm = _raw_llm("openai", model, "https://fixture.invalid/v1", "fixture-key", 256, purpose)
    await llm.generate([], **({"thinking": override} if override else {}))
    assert payloads[0]["model"] == model and payloads[0]["max_tokens"] == 256
    assert payloads[0].get("thinking") == expected


@pytest.mark.asyncio
async def test_provider_retry_reenters_http_pacer_after_429(monkeypatch):
    from app.providers.resilience import ResilientLLM, RetryPolicy

    clock = Clock()
    pacer = EvaluationRequestPacer(
        {URL: {"fixture-model"}}, interval_seconds=15, cooldown_seconds=60,
        clock=clock, sleep=clock.sleep,
    )
    arrivals = []
    def respond(request):
        arrivals.append(clock())
        if len(arrivals) == 1:
            return httpx.Response(429, json={"error": {"message": "rate limited"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", partial(
        client_type, transport=httpx.MockTransport(respond)
    ))
    llm = ResilientLLM(
        openai_compatible.OpenAICompatibleLLM("https://fixture.invalid/v1", "fixture-key", "fixture-model"),
        provider="openai", model="fixture-model", purpose="eval_metric", route_id="fixture-route",
        store=SimpleNamespace(before_call=AsyncMock(return_value="closed"), record_success=AsyncMock()),
        policy=RetryPolicy(attempts=2, base_seconds=0, max_seconds=0),
    )
    with openai_compatible.use_llm_http_hooks(pacer.hooks()):
        assert (await llm.generate([])).content == "OK"
    assert arrivals == [100, 160]
    assert [row["http_status"] for row in pacer.records] == [429, 200]


@pytest.mark.asyncio
async def test_http_diagnostics_distinguish_context_identity_and_observed_cap(monkeypatch):
    from app.observability.context import bind_context, reset_context

    clock = Clock()
    pacer = EvaluationRequestPacer(
        {URL: {"fixture-model"}}, interval_seconds=15, cooldown_seconds=60,
        secrets=("private-fixture-key",), clock=clock, sleep=clock.sleep,
    )
    client_type = httpx.AsyncClient
    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", partial(
        client_type, transport=httpx.MockTransport(lambda request: httpx.Response(
            200, headers={"x-request-id": "provider-http-request"}, json={
                "id": "provider-completion", "model": "fixture-model",
                "choices": [{"message": {"content": "OK", "reasoning_content": "private reasoning"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
            },
        )),
    ))
    llm = openai_compatible.OpenAICompatibleLLM(
        "https://fixture.invalid/v1", "fixture-key", "fixture-model", max_output_tokens=256,
    )
    token = bind_context(request_id="case-request", run_id="evaluation-run", turn_id="turn-1")
    try:
        with openai_compatible.use_llm_http_hooks(pacer.hooks()):
            assert (await llm.generate([], max_tokens=1024)).content == "OK"
    finally:
        reset_context(token)
    record = pacer.records[0]
    assert record["request_id"] == "case-request"
    assert record["request_id_source"] == "observability_context"
    assert record["context_identity"] == {
        "request_id": "case-request", "run_id": "evaluation-run", "turn_id": "turn-1",
    }
    assert record["provider_request_id"] == "provider-http-request"
    assert record["provider_response_id"] == "provider-completion"
    assert record["requested_output_cap"] is None
    assert record["effective_output_cap"] == 256
    assert record["effective_output_cap_source"] == "max_tokens"
    assert record["usage"] == {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14}
    assert record["finish_reason"] == "stop"
    assert record["reasoning_chars"] == len("private reasoning")
    assert "private reasoning" not in json.dumps(record)


@pytest.mark.asyncio
async def test_stream_metadata_observation_preserves_bytes_and_hides_reasoning(monkeypatch):
    class Chunks(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            events = [
                {"model": "fixture-model", "choices": [{"delta": {"reasoning_content": "private reasoning"}}]},
                {"choices": [{"delta": {"content": "示例"}}]},
                {"choices": [{"delta": {}, "finish_reason": "length"}]},
                {"choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": 4}},
            ]
            raw = ("".join(f"data: {json.dumps(event, ensure_ascii=False)}\r\n\r\n" for event in events)
                   + "data: [DONE]\r\n\r\n").encode()
            # Split both JSON and UTF-8 characters across transport chunks.
            for index in range(0, len(raw), 7):
                yield raw[index:index + 7]

        async def aclose(self):
            self.closed = True

    clock = Clock()
    pacer = EvaluationRequestPacer(
        {URL: {"fixture-model"}}, interval_seconds=15, cooldown_seconds=60,
        clock=clock, sleep=clock.sleep,
    )
    stream = Chunks()
    client_type = httpx.AsyncClient
    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", partial(
        client_type, transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream)),
    ))
    llm = openai_compatible.OpenAICompatibleLLM(
        "https://fixture.invalid/v1", "fixture-key", "fixture-model",
    )
    with openai_compatible.use_llm_http_hooks(pacer.hooks()):
        assert [delta async for delta in llm.stream([])] == ["示例"]
    record = pacer.records[0]
    assert stream.closed
    assert record["http_status"] == 200
    assert record["finish_reason"] == "length"
    assert record["usage"] == {"prompt_tokens": 8, "completion_tokens": 4}
    assert record["answer_chars"] == 2
    assert record["reasoning_chars"] == len("private reasoning")
    assert "private reasoning" not in json.dumps(record)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
async def test_observer_value_error_propagates_and_closes_original_stream(monkeypatch, streaming):
    rejected = ValueError("fixture_model_identity_changed")

    class IdentityPacer(EvaluationRequestPacer):
        def _response_metadata(self, record, body):
            super()._response_metadata(record, body)
            if isinstance(body, dict) and body.get("model") == "unapproved-model":
                raise rejected

    class Chunks(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            if streaming:
                yield b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
                yield b'data: {"model":"unapproved-model","choices":[{"delta":{"content":"later"}}]}\n\n'
            else:
                yield b'{"model":"unapproved-model","choices":[{"message":{"content":"later"}}]}'

        async def aclose(self):
            self.closed = True

    clock = Clock()
    pacer = IdentityPacer(
        {URL: {"fixture-model"}}, interval_seconds=15, cooldown_seconds=60,
        clock=clock, sleep=clock.sleep,
    )
    stream = Chunks()
    client_type = httpx.AsyncClient
    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", partial(
        client_type, transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream)),
    ))
    llm = openai_compatible.OpenAICompatibleLLM(
        "https://fixture.invalid/v1", "fixture-key", "fixture-model",
    )
    emitted = []
    with openai_compatible.use_llm_http_hooks(pacer.hooks()), pytest.raises(ValueError) as caught:
        if streaming:
            async for delta in llm.stream([]):
                emitted.append(delta)
        else:
            await llm.generate([])
    assert caught.value is rejected
    assert emitted == (["first"] if streaming else [])
    assert stream.closed
