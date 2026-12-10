"""Opt-in pacing and safe HTTP diagnostics for a single evaluation process.

This does not infer a provider's quota window or change its retry policy. A
shared hook covers candidate, verifier, Judge, and their individual retries.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import json
import math
import re
import time

import httpx

from app.evaluation.scoring_deadline import get_scoring_deadline
from app.observability.context import current_context


class _MetadataStream(httpx.AsyncByteStream):
    """Observe bounded SSE lines while yielding the original bytes unchanged."""

    def __init__(self, delegate: httpx.AsyncByteStream, observe: Callable[[object], None]):
        self.delegate = delegate
        self.observe = observe
        self.pending = b""
        self.discarding = False

    def feed(self, chunk: bytes) -> None:
        lines = (self.pending + chunk).split(b"\n")
        self.pending = lines.pop()
        for line in lines:
            if self.discarding:
                self.discarding = False
                continue
            data = line.strip()
            if not data.startswith(b"data:"):
                continue
            data = data[5:].strip()
            if not data or data == b"[DONE]":
                continue
            try:
                body = json.loads(data)
            except (ValueError, UnicodeError):
                continue
            self.observe(body)
        # Diagnostics must not retain an unbounded event or a reasoning body.
        if len(self.pending) > 1024 * 1024:
            self.pending = b""
            self.discarding = True

    async def __aiter__(self):
        async for chunk in self.delegate:
            self.feed(chunk)
            yield chunk
        if self.pending and not self.discarding:
            self.feed(b"\n")

    async def aclose(self) -> None:
        await self.delegate.aclose()


class EvaluationRequestPacer:
    def __init__(
        self, routes: dict[str, set[str]], *, interval_seconds: float,
        cooldown_seconds: float, secrets: tuple[str, ...] = (),
        clock: Callable[[], float] = time.perf_counter,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if any(not math.isfinite(value) or value < 0 for value in (interval_seconds, cooldown_seconds)):
            raise ValueError("pacing_durations_must_be_finite_nonnegative")
        self.routes = routes
        self.interval_seconds = interval_seconds
        self.cooldown_seconds = cooldown_seconds
        self.secrets = tuple(value for value in secrets if value)
        self.clock, self.sleep = clock, sleep
        self.lock = asyncio.Lock()
        self.next_at = 0.0
        self.wait_ms = 0.0
        self.started = clock()
        self.records: list[dict] = []

    def minimum_wait_seconds(self, request_count: int, *, now: float | None = None) -> float:
        """Exact dispatch lower bound with zero response latency and no retries.

        ``next_at`` includes existing spacing debt and any observed 429 cooldown.
        There is no wait after the last dispatch, and no debt for zero requests.
        """
        if type(request_count) is not int or request_count < 0:
            raise ValueError("pacing_request_count_must_be_nonnegative_integer")
        if request_count == 0:
            return 0.0
        current = self.clock() if now is None else now
        return max(0.0, self.next_at - current) + (request_count - 1) * self.interval_seconds

    def _safe_message(self, value) -> str | None:
        if not isinstance(value, (str, int)):
            return None
        text = str(value)
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        text = re.sub(r"(?i)(?:sk-[\w-]+|bearer\s+[^\s,;]+)", "[REDACTED]", text)
        return text[:500]

    async def before_request(self, request: httpx.Request) -> None:
        url = str(request.url)
        if request.method != "POST" or url not in self.routes:
            return
        payload = json.loads(request.content)
        model = payload.get("model")
        if model not in self.routes[url]:
            raise ValueError("evaluation_model_route_mismatch")
        started = self.clock()
        try:
            async with self.lock:
                while (remaining := self.next_at - self.clock()) > 0:
                    await self.sleep(min(remaining, 60.0))
                self.next_at = self.clock() + self.interval_seconds
                request.extensions["resume_eval_request_index"] = len(self.records)
                context = current_context()
                deadline = get_scoring_deadline()
                context_request_id = context.get("request_id")
                evaluation_request_id = deadline.request_id if deadline is not None else None
                cap_field = next((key for key in ("max_completion_tokens", "max_tokens")
                                  if type(payload.get(key)) is int and payload[key] > 0), None)
                self.records.append({
                    "url": url, "requested_model": model, "stream": bool(payload.get("stream")),
                    "thinking_type": (payload.get("thinking") or {}).get("type"),
                    "reasoning_effort": payload.get("reasoning_effort"),
                    "request_id": self._safe_message(context_request_id or evaluation_request_id),
                    "request_id_source": ("observability_context" if context_request_id else
                                          "scoring_deadline_context" if evaluation_request_id else None),
                    "evaluation_request_id": self._safe_message(evaluation_request_id),
                    "context_identity": {
                        key: self._safe_message(context[key])
                        for key in ("request_id", "trace_id", "turn_id", "run_id", "case_id", "profile")
                        if key in context
                    },
                    "requested_output_cap": None,
                    "requested_output_cap_unavailable_reason": "not_observable_before_provider_cap",
                    "effective_output_cap": payload[cap_field] if cap_field else None,
                    "effective_output_cap_source": cap_field,
                    "started_after_ms": (self.clock() - self.started) * 1000,
                    "pacing_wait_ms": (self.clock() - started) * 1000,
                    "http_status": None,
                    "provider_request_id": None,
                    "finish_reason": None,
                    "usage": None,
                })
        finally:
            self.wait_ms += (self.clock() - started) * 1000

    async def after_response(self, response: httpx.Response) -> None:
        index = response.request.extensions.get("resume_eval_request_index")
        if index is None:
            return
        record = self.records[index]
        record["http_status"] = response.status_code
        record["provider_request_id"] = self._safe_message(
            response.headers.get("x-request-id") or response.headers.get("request-id")
        )
        if response.status_code < 400:
            if record["stream"]:
                observed = _MetadataStream(
                    response.stream, lambda body: self._response_metadata(record, body),
                )
                if response.is_stream_consumed:
                    observed.feed(response.content)
                    observed.feed(b"\n")
                else:
                    response.stream = observed
            else:
                await response.aread()
                try:
                    body = response.json()
                except ValueError:
                    record["response_metadata_unavailable"] = True
                else:
                    self._response_metadata(record, body)
            return
        record["retry_after"] = self._safe_message(response.headers.get("retry-after"))
        if response.status_code == 429:
            # The retry wrapper still honors Retry-After; this is an additional
            # operator-selected cooldown when this process sees a 429.
            self.next_at = max(self.next_at, self.clock() + self.cooldown_seconds)
        await response.aread()
        try:
            body = response.json()
        except ValueError:
            return
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            record["provider_error"] = {
                key: self._safe_message(error[key]) for key in ("type", "code", "message") if key in error
            }

    def _response_metadata(self, record: dict, body: object) -> None:
        if not isinstance(body, dict):
            record["response_metadata_unavailable"] = True
            return
        for source, target in (("model", "returned_model"), ("id", "provider_response_id")):
            if body.get(source) is not None:
                record[target] = self._safe_message(body[source])
        usage = body.get("usage")
        if isinstance(usage, dict):
            record["usage"] = {
                key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                if type(usage.get(key)) is int and usage[key] >= 0
            }
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            if not isinstance(usage, dict):
                record["response_metadata_unavailable"] = True
            return
        choice = choices[0]
        if choice.get("finish_reason") is not None:
            record["finish_reason"] = self._safe_message(choice["finish_reason"])
        message = choice.get("delta" if record["stream"] else "message")
        if not isinstance(message, dict):
            return
        for source, target in (("content", "answer_chars"), ("reasoning_content", "reasoning_chars")):
            value = message.get(source)
            if isinstance(value, str):
                record[target] = (record.get(target, 0) if record["stream"] else 0) + len(value)

    def hooks(self) -> dict:
        return {"request": [self.before_request], "response": [self.after_response]}
