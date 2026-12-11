"""Request-local model invocation metering for one RAG answer."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Any
from decimal import Decimal

from app.ingestion.tokenizer import estimate_tokens
from app.observability.logging import log_event
from app.providers.base import (
    EmbeddingProvider,
    LLMProvider,
    LLMResult,
    ProviderPerformance,
    ProviderRequestNotSentError,
    CallUsage,
    RerankProvider,
    StreamUsage,
    collect_call_usage,
    measure_stream_performance,
)


logger = logging.getLogger(__name__)


class ExecutionCallLimitError(RuntimeError):
    code = "rag_call_limit_reached"


@dataclass(frozen=True)
class InvocationRecord:
    purpose: str
    latency_ms: int
    provider: str | None = None
    model: str | None = None
    route_id: str | None = None
    capability: str | None = None
    attempt: int = 1
    token_in: int = 0
    token_out: int = 0
    cost: float | None = None
    currency: str | None = None
    cost_basis: str | None = None
    status: str = "completed"
    counted: bool = True
    model_call_id: str = ""
    provider_ttft_ms: float | None = None
    provider_tpot_ms: float | None = None
    provider_output_span_ms: float | None = None
    provider_token_out: int | None = None
    provider_ttft_reason: str = "not_measured"
    provider_tpot_reason: str = "not_measured"
    provider_timing_basis: str | None = None
    usage_source: str = "unknown"


@dataclass(frozen=True)
class ExecutionMeterSummary:
    """计数内 LLM 调用的性能汇总；任一调用缺测，对应汇总保持未知。

    TTFT 为每次调用均值，output_span 与可信 token_out 为合计；TPOT 为
    sum(output_span) / sum(token_out - 1)，不是调用 TPOT 的简单平均。
    原始逐次值和缺测原因始终留在 InvocationRecord，非 LLM 调用不参与。
    """
    model_calls: int
    call_limit: int
    calls_by_purpose: dict[str, int]
    cost: float | None
    token_in: int
    token_out: int
    latency_ms: int
    currency: str | None
    cost_basis: str | None
    provider_ttft_ms: float | None = None
    provider_tpot_ms: float | None = None
    provider_output_span_ms: float | None = None
    provider_token_out: int | None = None
    provider_ttft_reason: str = "not_measured"
    provider_tpot_reason: str = "not_measured"
    provider_timing_basis: str | None = None
    usage_source: str = "unknown"


def _performance_summary(records: list[InvocationRecord]) -> ProviderPerformance:
    calls = [record for record in records if record.capability == "llm"]
    if not calls:
        return ProviderPerformance(
            provider_ttft_reason="no_llm_calls", provider_tpot_reason="no_llm_calls"
        )

    def combined(name: str) -> str | None:
        values = {getattr(record, name) for record in calls}
        return next(iter(values)) if len(values) == 1 else "mixed"

    ttfts = [record.provider_ttft_ms for record in calls]
    spans = [record.provider_output_span_ms for record in calls]
    tokens = [record.provider_token_out for record in calls]
    complete_tpot = all(record.provider_tpot_ms is not None for record in calls)
    return ProviderPerformance(
        provider_ttft_ms=(sum(ttfts) / len(calls) if all(x is not None for x in ttfts)
                          else None),
        provider_output_span_ms=sum(spans) if all(x is not None for x in spans) else None,
        provider_token_out=sum(tokens) if all(x is not None for x in tokens) else None,
        provider_tpot_ms=sum(spans) / sum(x - 1 for x in tokens) if complete_tpot else None,
        provider_ttft_reason=combined("provider_ttft_reason"),
        provider_tpot_reason=combined("provider_tpot_reason"),
        provider_timing_basis="client_observed_stream_summary_v1",
        usage_source=combined("usage_source"),
    )


@dataclass(frozen=True)
class InvocationPricing:
    input_price: Decimal
    output_price: Decimal
    request_price: Decimal
    billing_mode: str
    cost_basis: str
    currency: str = "USD"
    cache_read_price: Decimal | None = None
    cache_write_price: Decimal | None = None

    def reserved_cost(self, payload: Any, max_output_tokens: int) -> float:
        from app.observability.budget import estimate_reserved_cost, serialized_request_bytes

        return float(
            estimate_reserved_cost(
                serialized_request_bytes(payload),
                max_output_tokens,
                self.input_price,
                self.output_price,
                request_price=self.request_price,
                billing_mode=self.billing_mode,
            )
        )

    def actual_cost(
        self, token_in: int, token_out: int, *, cache_read_tokens: int = 0, cache_write_tokens: int = 0
    ) -> float:
        from app.observability.budget import estimate_actual_cost

        if self.billing_mode in {"per_request", "subscription"}:
            return float(self.request_price)
        return float(
            estimate_actual_cost(
                token_in,
                token_out,
                self.input_price,
                self.output_price,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                cache_read_price=self.cache_read_price,
                cache_write_price=self.cache_write_price,
            )
        )


@dataclass
class ExecutionMeter:
    call_limit: int = 7
    started_at: float = field(default_factory=time.perf_counter)
    records: list[InvocationRecord] = field(default_factory=list)
    failover_events: list[dict[str, Any]] = field(default_factory=list)
    _active_calls: int = 0

    def record_failover(
        self,
        *,
        capability: str,
        from_route: str,
        to_route: str,
        reason: str,
    ) -> None:
        self.failover_events.append(
            {
                "capability": capability,
                "from": from_route,
                "to": to_route,
                "reason": reason,
                "offset_ms": max(0, int((time.perf_counter() - self.started_at) * 1000)),
            }
        )

    @property
    def model_calls(self) -> int:
        return sum(record.counted for record in self.records) + self._active_calls

    @property
    def remaining_calls(self) -> int:
        return max(0, self.call_limit - self.model_calls)

    def require_capacity(self, count: int = 1) -> None:
        if count < 0:
            raise ValueError("count must be non-negative")
        if self.remaining_calls < count:
            raise ExecutionCallLimitError("RAG provider call limit reached")

    def begin(self) -> float:
        self.require_capacity()
        self._active_calls += 1
        return time.perf_counter()

    def begin_attempt(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        route_id: str | None = None,
    ) -> tuple[float, int]:
        started = self.begin()
        key = route_id or f"{provider or 'unknown'}:{model or 'unknown'}"
        scope = _provider_attempt_scope.get()
        if scope is None:
            # A direct Metered provider call is one logical attempt. Retry
            # wrappers install a scope around the whole retry loop below.
            attempt = 1
        else:
            attempt = scope.get(key, 0) + 1
            scope[key] = attempt
        return started, attempt

    def finish(
        self,
        purpose: str,
        started: float,
        *,
        token_in: int = 0,
        token_out: int = 0,
        cost: float | None = None,
        currency: str | None = None,
        cost_basis: str | None = None,
        status: str = "completed",
        counted: bool = True,
        provider: str | None = None,
        model: str | None = None,
        route_id: str | None = None,
        capability: str | None = None,
        attempt: int = 1,
        performance: ProviderPerformance | None = None,
    ) -> None:
        if self._active_calls <= 0:
            raise RuntimeError("execution meter call was not started")
        self._active_calls -= 1
        model_call_id = str(uuid.uuid4())
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        record = InvocationRecord(
            model_call_id=model_call_id,
            purpose=purpose,
            latency_ms=latency_ms,
            provider=provider,
            model=model,
            route_id=route_id,
            capability=capability,
            attempt=max(1, int(attempt)),
            token_in=max(0, int(token_in or 0)),
            token_out=max(0, int(token_out or 0)),
            cost=float(cost) if cost is not None else None,
            currency=currency,
            cost_basis=cost_basis,
            status=status,
            counted=counted,
            **asdict(performance or ProviderPerformance()),
        )
        self.records.append(record)
        log_event(
            logger,
            "provider.call",
            model_call_id=model_call_id,
            provider=provider,
            model=model,
            capability=capability,
            purpose=purpose,
            status=status,
            counted=counted,
            latency_ms=latency_ms,
            attempt=record.attempt,
            retry_count=max(0, record.attempt - 1),
            cost_usd=record.cost,
            currency=currency,
            **asdict(performance or ProviderPerformance()),
        )
        if cost is not None:
            # Keep the metric's outcome deliberately low-cardinality; exception
            # type strings belong in structured logs, never metric labels.
            from app.observability.metrics import observe_model_cost

            observe_model_cost(
                purpose=purpose,
                outcome="completed" if status == "completed" else "failed",
                cost_usd=float(cost),
            )
        if counted and provider and model and capability:
            from app.observability.metrics import observe_provider_attempt, observe_provider_retry

            observe_provider_attempt(
                provider=provider,
                model=model,
                capability=capability,
                purpose=purpose,
                outcome="completed" if status == "completed" else "failed",
            )
            if attempt > 1:
                observe_provider_retry(
                    provider=provider,
                    model=model,
                    capability=capability,
                    purpose=purpose,
                    reason=status.removeprefix("failed:") or "retry",
                )

    def summary(self) -> ExecutionMeterSummary:
        counted_records = [record for record in self.records if record.counted]
        calls_by_purpose: dict[str, int] = {}
        for record in counted_records:
            calls_by_purpose[record.purpose] = calls_by_purpose.get(record.purpose, 0) + 1
        costs = [record.cost for record in counted_records]
        currencies = {record.currency for record in counted_records if record.currency}
        bases = {record.cost_basis for record in counted_records if record.cost_basis}
        return ExecutionMeterSummary(
            model_calls=len(counted_records),
            call_limit=self.call_limit,
            calls_by_purpose=calls_by_purpose,
            cost=(round(sum(cost for cost in costs if cost is not None), 10) if all(cost is not None for cost in costs) else None),
            token_in=sum(record.token_in for record in counted_records),
            token_out=sum(record.token_out for record in counted_records),
            latency_ms=max(0, int((time.perf_counter() - self.started_at) * 1000)),
            currency=next(iter(currencies)) if len(currencies) == 1 else ("mixed" if currencies else None),
            cost_basis=next(iter(bases)) if len(bases) == 1 else ("mixed" if bases else None),
            **asdict(_performance_summary(counted_records)),
        )


_current_meter: ContextVar[ExecutionMeter | None] = ContextVar(
    "rag_execution_meter", default=None
)
_provider_attempt_scope: ContextVar[dict[str, int] | None] = ContextVar(
    "provider_attempt_scope", default=None
)


def current_execution_meter() -> ExecutionMeter | None:
    return _current_meter.get()


@contextmanager
def provider_attempt_scope(route_id: str | None = None) -> Iterator[None]:
    """Scope attempt numbers to one logical provider call and its retries."""
    existing = _provider_attempt_scope.get()
    if existing is not None:
        yield
        return
    token = _provider_attempt_scope.set({})
    try:
        yield
    finally:
        _provider_attempt_scope.reset(token)


def _settled_call_cost(
    usage: CallUsage, pricing: InvocationPricing | None, estimated_cost: float | None
) -> float | None:
    """An embedding or rerank call costs the usage its provider reported, else the estimate."""

    if usage.reported and pricing is not None:
        return pricing.actual_cost(usage.token_in, usage.token_out)
    return estimated_cost


def _failure_cost(exc: BaseException, reserved_cost: float | None) -> float | None:
    from app.observability.budget import ModelBudgetExceededError

    from app.providers.billing import unbilled_failure_reason

    # Only an attempt that provably did no billable work costs zero (the same
    # rule the ledger settles by). Other failures keep their conservative
    # estimate and counted status.
    if isinstance(exc, (ModelBudgetExceededError, ProviderRequestNotSentError)):
        return 0.0
    if unbilled_failure_reason(exc) is not None:
        return 0.0
    return reserved_cost


def _provider_call_was_attempted(exc: BaseException) -> bool:
    from app.observability.budget import ModelBudgetExceededError

    return not isinstance(exc, (ModelBudgetExceededError, ProviderRequestNotSentError))


@contextmanager
def use_execution_meter(*, call_limit: int = 7) -> Iterator[ExecutionMeter]:
    meter = ExecutionMeter(call_limit=max(1, int(call_limit)))
    token = _current_meter.set(meter)
    try:
        yield meter
    finally:
        _current_meter.reset(token)


class MeteredLLM:
    """Adapter that counts one provider request per generate/stream invocation."""

    def __init__(
        self,
        delegate: LLMProvider,
        *,
        purpose: str,
        estimated_cost: float | None = None,
        currency: str | None = None,
        cost_basis: str | None = None,
        pricing: InvocationPricing | None = None,
        max_output_tokens: int = 4096,
        provider: str | None = None,
        model: str | None = None,
        route_id: str | None = None,
    ) -> None:
        self.delegate = delegate
        self.purpose = purpose
        self.estimated_cost = estimated_cost
        self.currency = currency
        self.cost_basis = cost_basis
        self.pricing = pricing
        self.max_output_tokens = max(1, int(max_output_tokens))
        self.provider = provider
        self.model = model
        self.route_id = route_id

    def _reserved_cost(self, messages: list[dict], kwargs: dict[str, Any]) -> float | None:
        if self.estimated_cost is not None:
            return self.estimated_cost
        if self.pricing is None:
            return None
        cap = max(1, int(kwargs.get("max_tokens", self.max_output_tokens)))
        return self.pricing.reserved_cost({"messages": messages}, cap)

    async def generate(self, messages: list[dict], **kwargs: Any) -> LLMResult:
        meter = current_execution_meter()
        if meter is None:
            return await self.delegate.generate(messages, **kwargs)
        started, attempt = meter.begin_attempt(
            provider=self.provider,
            model=self.model,
            route_id=self.route_id,
        )
        reserved_cost = self._reserved_cost(messages, kwargs)
        performance = ProviderPerformance(
            provider_ttft_reason="non_streaming", provider_tpot_reason="non_streaming"
        )
        try:
            result = await self.delegate.generate(messages, **kwargs)
        except BaseException as exc:
            meter.finish(
                self.purpose,
                started,
                cost=_failure_cost(exc, reserved_cost),
                currency=self.currency or (self.pricing.currency if self.pricing else None),
                cost_basis=self.cost_basis or (self.pricing.cost_basis if self.pricing else None),
                status=f"failed:{type(exc).__name__}",
                counted=_provider_call_was_attempted(exc),
                provider=self.provider,
                model=self.model,
                route_id=self.route_id,
                capability="llm",
                attempt=attempt,
                performance=performance,
            )
            raise
        if result.cost > 0:
            recorded_cost = result.cost
        elif self.pricing is not None:
            recorded_cost = (
                self.pricing.actual_cost(
                    result.token_in,
                    result.token_out,
                    cache_read_tokens=result.cache_read_tokens,
                    cache_write_tokens=result.cache_write_tokens,
                )
                if result.token_in
                or result.token_out
                or self.pricing.billing_mode in {"per_request", "subscription"}
                else reserved_cost
            )
        else:
            recorded_cost = result.cost if result.cost == 0 else reserved_cost
        meter.finish(
            self.purpose,
            started,
            token_in=result.token_in,
            token_out=result.token_out,
            cost=recorded_cost,
            currency=self.currency or (self.pricing.currency if self.pricing else None),
            cost_basis=self.cost_basis or (self.pricing.cost_basis if self.pricing else None),
            provider=self.provider,
            model=self.model,
            route_id=self.route_id,
            capability="llm",
            attempt=attempt,
            performance=performance,
        )
        return result

    async def stream(self, messages: list[dict], **kwargs: Any) -> AsyncIterator[str]:
        meter = current_execution_meter()
        if meter is None:
            stream = getattr(self.delegate, "stream", None)
            if callable(stream):
                delegate_stream = stream(messages, **kwargs)
                async with aclosing(delegate_stream):
                    async for delta in delegate_stream:
                        yield delta
            else:
                result = await self.delegate.generate(messages, **kwargs)
                for index in range(0, len(result.content), 48):
                    yield result.content[index : index + 48]
            return
        started, attempt = meter.begin_attempt(
            provider=self.provider,
            model=self.model,
            route_id=self.route_id,
        )
        reserved_cost = self._reserved_cost(messages, kwargs)
        status = "completed"
        recorded_cost = reserved_cost
        counted = True
        chunks: list[str] = []
        token_in = 0
        token_out = 0
        usage = StreamUsage()
        measurement = None
        try:
            stream = getattr(self.delegate, "stream", None)
            if callable(stream):
                with measure_stream_performance() as measurement:
                    usage = measurement.usage
                    delegate_stream = stream(messages, **kwargs)
                    async with aclosing(delegate_stream):
                        async for delta in delegate_stream:
                            measurement.observe(delta)
                            chunks.append(delta)
                            yield delta
                    measurement.completed = True
            else:
                result = await self.delegate.generate(messages, **kwargs)
                chunks.append(result.content)
                for index in range(0, len(result.content), 48):
                    yield result.content[index : index + 48]
        except BaseException as exc:
            status = f"failed:{type(exc).__name__}"
            # Text already reached the caller: the ledger charges it in full,
            # and the meter must agree.
            recorded_cost = reserved_cost if chunks else _failure_cost(exc, reserved_cost)
            counted = _provider_call_was_attempted(exc)
            raise
        finally:
            if status == "completed":
                if usage.reported:
                    token_in, token_out = usage.token_in, usage.token_out
                else:
                    token_in = estimate_tokens(
                        json.dumps(messages, ensure_ascii=False, default=str)
                    )
                    token_out = estimate_tokens("".join(chunks))
                if self.pricing is not None:
                    recorded_cost = self.pricing.actual_cost(
                        token_in,
                        token_out,
                        cache_read_tokens=usage.cache_read_tokens if usage.reported else 0,
                        cache_write_tokens=usage.cache_write_tokens if usage.reported else 0,
                    )
            meter.finish(
                self.purpose,
                started,
                token_in=token_in,
                token_out=token_out,
                cost=recorded_cost,
                currency=self.currency or (self.pricing.currency if self.pricing else None),
                cost_basis=self.cost_basis or (self.pricing.cost_basis if self.pricing else None),
                status=status,
                counted=counted,
                provider=self.provider,
                model=self.model,
                route_id=self.route_id,
                capability="llm",
                attempt=attempt,
                performance=(
                    measurement.performance() if measurement is not None
                    else ProviderPerformance(
                        provider_ttft_reason="non_streaming",
                        provider_tpot_reason="non_streaming",
                        usage_source="local_estimate" if status == "completed" else "unknown",
                    )
                ),
            )


class MeteredEmbedding:
    def __init__(
        self,
        delegate: EmbeddingProvider,
        *,
        estimated_cost: float | None = None,
        currency: str | None = None,
        cost_basis: str | None = None,
        pricing: InvocationPricing | None = None,
        provider: str | None = None,
        model: str | None = None,
        route_id: str | None = None,
    ) -> None:
        self.delegate = delegate
        self.estimated_cost = estimated_cost
        self.currency = currency
        self.cost_basis = cost_basis
        self.pricing = pricing
        self.provider = provider
        self.model = model
        self.route_id = route_id

    async def embed(self, texts: list[str]) -> list[list[float]]:
        meter = current_execution_meter()
        if meter is None:
            return await self.delegate.embed(texts)
        started, attempt = meter.begin_attempt(
            provider=self.provider,
            model=self.model,
            route_id=self.route_id,
        )
        estimated_cost = (
            self.estimated_cost
            if self.estimated_cost is not None
            else (
                self.pricing.reserved_cost({"input": texts}, 1)
                if self.pricing is not None
                else None
            )
        )
        try:
            with collect_call_usage() as usage:
                vectors = await self.delegate.embed(texts)
        except BaseException as exc:
            meter.finish(
                "embedding",
                started,
                cost=_failure_cost(exc, estimated_cost),
                currency=self.currency or (self.pricing.currency if self.pricing else None),
                cost_basis=self.cost_basis or (self.pricing.cost_basis if self.pricing else None),
                status=f"failed:{type(exc).__name__}",
                counted=_provider_call_was_attempted(exc),
                provider=self.provider,
                model=self.model,
                route_id=self.route_id,
                capability="embedding",
                attempt=attempt,
            )
            raise
        meter.finish(
            "embedding",
            started,
            cost=_settled_call_cost(usage, self.pricing, estimated_cost),
            currency=self.currency or (self.pricing.currency if self.pricing else None),
            cost_basis=self.cost_basis or (self.pricing.cost_basis if self.pricing else None),
            provider=self.provider,
            model=self.model,
            route_id=self.route_id,
            capability="embedding",
            attempt=attempt,
        )
        return vectors


class MeteredReranker:
    def __init__(
        self,
        delegate: RerankProvider,
        *,
        estimated_cost: float | None = None,
        currency: str | None = None,
        cost_basis: str | None = None,
        pricing: InvocationPricing | None = None,
        provider: str | None = None,
        model: str | None = None,
        route_id: str | None = None,
    ) -> None:
        self.delegate = delegate
        self.estimated_cost = estimated_cost
        self.currency = currency
        self.cost_basis = cost_basis
        self.pricing = pricing
        self.provider = provider
        self.model = model
        self.route_id = route_id

    async def rerank(self, query: str, docs: list[str]) -> list[float]:
        meter = current_execution_meter()
        if meter is None:
            return await self.delegate.rerank(query, docs)
        started, attempt = meter.begin_attempt(
            provider=self.provider,
            model=self.model,
            route_id=self.route_id,
        )
        estimated_cost = (
            self.estimated_cost
            if self.estimated_cost is not None
            else (
                self.pricing.reserved_cost(
                    {"query": query, "documents": docs}, 1
                )
                if self.pricing is not None
                else None
            )
        )
        try:
            with collect_call_usage() as usage:
                scores = await self.delegate.rerank(query, docs)
        except BaseException as exc:
            meter.finish(
                "rerank",
                started,
                cost=_failure_cost(exc, estimated_cost),
                currency=self.currency or (self.pricing.currency if self.pricing else None),
                cost_basis=self.cost_basis or (self.pricing.cost_basis if self.pricing else None),
                status=f"failed:{type(exc).__name__}",
                counted=_provider_call_was_attempted(exc),
                provider=self.provider,
                model=self.model,
                route_id=self.route_id,
                capability="rerank",
                attempt=attempt,
            )
            raise
        meter.finish(
            "rerank",
            started,
            cost=_settled_call_cost(usage, self.pricing, estimated_cost),
            currency=self.currency or (self.pricing.currency if self.pricing else None),
            cost_basis=self.cost_basis or (self.pricing.cost_basis if self.pricing else None),
            provider=self.provider,
            model=self.model,
            route_id=self.route_id,
            capability="rerank",
            attempt=attempt,
        )
        return scores
