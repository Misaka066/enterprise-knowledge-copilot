"""Retry, distributed circuit breaking and safe LLM failover wrappers."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, TypeVar

logger = logging.getLogger(__name__)

import httpx
from redis.asyncio import Redis
from sqlalchemy.exc import DBAPIError, OperationalError

from app.config import settings
from app.observability.metrics import (
    PROVIDER_CIRCUITS,
    PROVIDER_FAILOVERS,
    observe_provider,
    set_provider_metadata_health,
)
from app.observability.execution_meter import current_execution_meter, provider_attempt_scope
from app.providers.base import (
    EmbeddingProvider,
    LLMProvider,
    LLMResult,
    OcrProvider,
    ProviderInvalidResponseError,
    RerankProvider,
    VisionProvider,
)
from app.providers.billing import carry_attempt_failures


T = TypeVar("T")
MetadataProbe = Callable[[], Awaitable[str]]


class ProviderCircuitOpenError(RuntimeError):
    code = "provider_circuit_open"


class ProviderUnavailableError(RuntimeError):
    code = "provider_unavailable"


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 3
    base_seconds: float = 0.25
    max_seconds: float = 2.0
    retry_after_max_seconds: float = 5.0

    @classmethod
    def from_runtime(cls, runtime: dict[str, Any] | None) -> "RetryPolicy":
        values = runtime or {}
        defaults = cls.from_settings()
        return cls(
            attempts=max(1, int(values.get("provider_retry_attempts", defaults.attempts))),
            base_seconds=max(0.0, float(values.get("provider_retry_base_seconds", defaults.base_seconds))),
            max_seconds=max(0.0, float(values.get("provider_retry_max_seconds", defaults.max_seconds))),
            retry_after_max_seconds=max(0.0, float(values.get(
                "provider_retry_after_max_seconds", defaults.retry_after_max_seconds))),
        )

    @classmethod
    def from_settings(cls) -> "RetryPolicy":
        return cls(
            attempts=max(1, int(settings.provider_retry_attempts)),
            base_seconds=max(0.0, float(settings.provider_retry_base_seconds)),
            max_seconds=max(0.0, float(settings.provider_retry_max_seconds)),
        )


def _http_status(exc: BaseException) -> int | None:
    if isinstance(exc, httpx.HTTPStatusError):
        return int(exc.response.status_code)
    return None


def is_retryable_provider_error(exc: BaseException) -> bool:
    if isinstance(exc, ProviderCircuitOpenError):
        return True
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, TimeoutError)):
        return True
    if isinstance(exc, ProviderInvalidResponseError):
        # A relay's HTML maintenance/error page is an unavailable provider:
        # retry, trip the circuit and allow failover like a 503.
        return exc.gateway_page
    status = _http_status(exc)
    return status in {408, 429} or bool(status is not None and status >= 500)


def is_failover_provider_error(exc: BaseException) -> bool:
    """Return True when switching to a standby provider/model can recover safely.

    Includes all transient/circuit-open errors plus provider-specific failures
    such as expired credentials (401/403), exhausted provider balance (402),
    removed/missing upstream model (404), and malformed upstream responses.
    Never fails over on local budget enforcement or client payload errors (400/413/422).
    """
    if is_retryable_provider_error(exc):
        return True
    if isinstance(exc, ProviderInvalidResponseError):
        return True
    status = _http_status(exc)
    return status in {401, 402, 403, 404}


def is_retryable_read_error(exc: BaseException) -> bool:
    """Only transient database transport errors may replay an isolated read."""
    if isinstance(exc, OperationalError):
        return True
    return isinstance(exc, DBAPIError) and bool(getattr(exc, "connection_invalidated", False))


def retry_after_seconds(exc: BaseException, *, maximum: float = 5.0) -> float | None:
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    value = exc.response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return min(maximum, max(0.0, float(value)))
    except ValueError:
        return None


def full_jitter_delay(policy: RetryPolicy, attempt: int, *, rand: Callable[[], float] = random.random) -> float:
    ceiling = min(policy.max_seconds, policy.base_seconds * (2 ** max(0, attempt - 1)))
    return max(0.0, ceiling * min(1.0, max(0.0, rand())))


async def retry_async(
    operation: Callable[[], Awaitable[T]],
    *,
    policy: RetryPolicy | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    rand: Callable[[], float] = random.random,
) -> T:
    """Retry only classified network failures and preserve the final exception."""
    effective = policy or RetryPolicy.from_settings()
    failures: list[BaseException] = []
    for attempt in range(1, effective.attempts + 1):
        try:
            return await operation()
        except BaseException as exc:
            if not is_retryable_provider_error(exc) or attempt >= effective.attempts:
                carry_attempt_failures(exc, failures)
                raise
            failures.append(exc)
            delay = retry_after_seconds(exc, maximum=effective.retry_after_max_seconds)
            if delay is None:
                delay = full_jitter_delay(effective, attempt, rand=rand)
            await sleep(delay)
    raise RuntimeError("unreachable")


async def retry_read_async(
    operation: Callable[[], Awaitable[T]],
    *,
    policy: RetryPolicy | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    rand: Callable[[], float] = random.random,
) -> T:
    """Retry an idempotent DB read; callers must create a new session each try."""
    effective = policy or RetryPolicy.from_settings()
    for attempt in range(1, effective.attempts + 1):
        try:
            return await operation()
        except BaseException as exc:
            if not is_retryable_read_error(exc) or attempt >= effective.attempts:
                raise
            await sleep(full_jitter_delay(effective, attempt, rand=rand))
    raise RuntimeError("unreachable")


class ProviderCircuitStore:
    """Redis-backed route circuit with a fail-open local fallback on Redis errors."""

    def __init__(self, redis_url: str | None = None) -> None:
        self._redis = Redis.from_url(redis_url or settings.redis_url, decode_responses=True)
        self._local_open_until: dict[str, float] = {}

    @staticmethod
    def _key(route: str, suffix: str) -> str:
        digest = hashlib.sha256(route.encode("utf-8")).hexdigest()[:24]
        return f"ekc:provider-circuit:{digest}:{suffix}"

    async def before_call(self, route: str) -> str:
        """Return ``closed`` or ``half_open``; reject an open route."""
        try:
            open_key = self._key(route, "open")
            if await self._redis.exists(open_key):
                raise ProviderCircuitOpenError(route)
            probe_required = await self._redis.exists(self._key(route, "probe-required"))
            if probe_required:
                acquired = await self._redis.set(
                    self._key(route, "probe"), "1", nx=True, ex=max(1, settings.provider_circuit_open_seconds)
                )
                if not acquired:
                    raise ProviderCircuitOpenError(route)
                return "half_open"
            return "closed"
        except ProviderCircuitOpenError:
            raise
        except Exception:
            now = time.monotonic()
            if self._local_open_until.get(route, 0.0) > now:
                raise ProviderCircuitOpenError(route)
            return "closed"

    async def record_success(self, route: str) -> None:
        try:
            await self._redis.delete(
                self._key(route, "failures"),
                self._key(route, "backoff"),
                self._key(route, "open"),
                self._key(route, "probe-required"),
                self._key(route, "probe"),
            )
        except Exception:
            self._local_open_until.pop(route, None)

    async def record_failure(self, route: str) -> str | None:
        """Record a retryable terminal failure and return a transition when opened."""
        try:
            failures_key = self._key(route, "failures")
            failures = int(await self._redis.incr(failures_key))
            if failures == 1:
                await self._redis.expire(failures_key, max(1, settings.provider_circuit_window_seconds))
            if failures < settings.provider_circuit_failure_threshold:
                return None
            backoff_key = self._key(route, "backoff")
            level = int(await self._redis.incr(backoff_key))
            await self._redis.expire(backoff_key, 3600)
            open_seconds = min(
                max(1, settings.provider_circuit_max_open_seconds),
                max(1, settings.provider_circuit_open_seconds) * (2 ** max(0, level - 1)),
            )
            await self._redis.set(self._key(route, "open"), str(open_seconds), ex=open_seconds)
            await self._redis.set(self._key(route, "probe-required"), "1", ex=3600)
            await self._redis.delete(self._key(route, "probe"))
            return "open"
        except Exception:
            self._local_open_until[route] = time.monotonic() + max(1, settings.provider_circuit_open_seconds)
            return "open"

    async def snapshot(self, route: str) -> dict[str, Any]:
        """Return bounded circuit state without exposing a route's credential or URL."""
        try:
            open_key = self._key(route, "open")
            is_open = bool(await self._redis.exists(open_key))
            probe_required = bool(await self._redis.exists(self._key(route, "probe-required")))
            failure_raw = await self._redis.get(self._key(route, "failures"))
            ttl = await self._redis.ttl(open_key) if is_open else 0
            return {
                "state": "open" if is_open else ("half_open_pending" if probe_required else "closed"),
                "retry_after_seconds": max(0, int(ttl or 0)),
                "recent_retryable_failures": max(0, int(failure_raw or 0)),
                "backend": "redis",
            }
        except Exception:
            remaining = self._local_open_until.get(route, 0.0) - time.monotonic()
            return {
                "state": "open" if remaining > 0 else "closed",
                "retry_after_seconds": max(0, int(remaining)),
                "recent_retryable_failures": 0,
                "backend": "local_fallback",
            }


_store: ProviderCircuitStore | None = None


def circuit_store() -> ProviderCircuitStore:
    global _store
    if _store is None:
        _store = ProviderCircuitStore()
    return _store


@dataclass
class _RuntimeRoute:
    provider: str
    model: str
    capability: str
    purpose: str
    route_id: str
    metadata_probe: MetadataProbe | None = None
    metadata_state: str = "not_checked"
    metadata_checked_at: float | None = None


class ProviderRuntimeRegistry:
    """In-memory descriptors only; credentials stay inside probe closures."""

    def __init__(self, store: ProviderCircuitStore | None = None) -> None:
        self.store = store or circuit_store()
        self._routes: dict[str, _RuntimeRoute] = {}

    def register(
        self,
        *,
        provider: str,
        model: str,
        capability: str,
        purpose: str,
        route_id: str,
        metadata_probe: MetadataProbe | None = None,
    ) -> None:
        route = self._routes.get(route_id)
        if route is None:
            self._routes[route_id] = _RuntimeRoute(
                provider=provider,
                model=model,
                capability=capability,
                purpose=purpose,
                route_id=route_id,
                metadata_probe=metadata_probe,
            )
            return
        route.purpose = purpose
        if metadata_probe is not None:
            route.metadata_probe = metadata_probe

    async def probe_all(self) -> None:
        for route in tuple(self._routes.values()):
            if route.metadata_probe is None:
                continue
            try:
                outcome = await route.metadata_probe()
            except Exception:  # The probe must never terminate application startup.
                outcome = "unavailable"
            route.metadata_state = outcome
            route.metadata_checked_at = time.time()
            set_provider_metadata_health(
                provider=route.provider,
                model=route.model,
                capability=route.capability,
                healthy=outcome == "ok",
            )

    async def snapshot(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for route in sorted(self._routes.values(), key=lambda item: item.route_id):
            circuit = await self.store.snapshot(route.route_id)
            result.append(
                {
                    "provider": route.provider,
                    "model": route.model,
                    "capability": route.capability,
                    "purpose": route.purpose,
                    "route_hash": hashlib.sha256(route.route_id.encode("utf-8")).hexdigest()[:16],
                    "metadata_state": route.metadata_state,
                    "metadata_checked_at": route.metadata_checked_at,
                    "circuit": circuit,
                }
            )
        return result


_runtime_registry: ProviderRuntimeRegistry | None = None


def provider_runtime_registry() -> ProviderRuntimeRegistry:
    global _runtime_registry
    if _runtime_registry is None:
        _runtime_registry = ProviderRuntimeRegistry()
    return _runtime_registry


def metadata_probe_for(provider: str, base_url: str, api_key: str) -> MetadataProbe:
    """Construct a no-prompt metadata probe; values are never placed in health output."""

    async def probe() -> str:
        if provider in {"dev", "local_bge"}:
            return "ok"
        normalized = base_url.rstrip("/")
        if not normalized:
            return "configuration_error"
        suffix = "/api/tags" if provider == "ollama" else "/models"
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        try:
            async with httpx.AsyncClient(
                timeout=max(0.1, float(settings.provider_metadata_health_timeout_seconds))
            ) as client:
                response = await client.get(f"{normalized}{suffix}", headers=headers)
        except httpx.TimeoutException:
            return "timeout"
        except httpx.HTTPError:
            return "unavailable"
        if 200 <= response.status_code < 400:
            return "ok"
        if response.status_code in {401, 403}:
            return "auth_failed"
        return f"http_{response.status_code // 100}xx"

    return probe


def register_provider_metadata_route(
    *,
    provider: str,
    model: str,
    capability: str,
    purpose: str,
    route_id: str,
    base_url: str,
    api_key: str,
) -> None:
    provider_runtime_registry().register(
        provider=provider,
        model=model,
        capability=capability,
        purpose=purpose,
        route_id=route_id,
        metadata_probe=metadata_probe_for(provider, base_url, api_key),
    )


def register_environment_provider_routes() -> None:
    """Register only configured deployment routes; workspace credentials remain opaque."""
    specs = [
        ("llm", settings.llm_provider, settings.llm_model, settings.llm_base_url, settings.llm_api_key),
        (
            "embedding",
            settings.embedding_provider,
            settings.embedding_model,
            settings.embedding_base_url,
            settings.embedding_api_key,
        ),
    ]
    if settings.rerank_provider != "none":
        specs.append(
            (
                "rerank",
                settings.rerank_provider,
                settings.rerank_model,
                settings.rerank_base_url,
                settings.rerank_api_key,
            )
        )
    for capability, provider, model, base_url, api_key in specs:
        route_id = f"{provider}:{model}:{capability}"
        register_provider_metadata_route(
            provider=provider,
            model=model,
            capability=capability,
            purpose="metadata",
            route_id=route_id,
            base_url=base_url,
            api_key=api_key,
        )


async def provider_metadata_health_loop(stop: asyncio.Event) -> None:
    """Run metadata checks at the configured cadence without generating tokens."""
    while not stop.is_set():
        await provider_runtime_registry().probe_all()
        try:
            await asyncio.wait_for(
                stop.wait(),
                timeout=max(1, int(settings.provider_metadata_health_interval_seconds)),
            )
        except TimeoutError:
            continue


async def provider_runtime_health() -> dict[str, Any]:
    return {"routes": await provider_runtime_registry().snapshot()}


class _ResilientProvider:
    def __init__(
        self,
        *,
        provider: str,
        model: str,
        capability: str,
        purpose: str,
        route_id: str | None = None,
        store: ProviderCircuitStore | None = None,
        policy: RetryPolicy | None = None,
        metadata_probe: MetadataProbe | None = None,
    ) -> None:
        self.provider = provider
        self.model = model
        self.capability = capability
        self.purpose = purpose
        self.route_id = route_id or f"{provider}:{model}:{capability}"
        self.store = store or circuit_store()
        self.policy = policy or RetryPolicy.from_settings()
        provider_runtime_registry().register(
            provider=provider,
            model=model,
            capability=capability,
            purpose=purpose,
            route_id=self.route_id,
            metadata_probe=metadata_probe,
        )

    async def _call(self, operation: Callable[[], Awaitable[T]]) -> T:
        started = time.perf_counter()
        try:
            state = await self.store.before_call(self.route_id)
        except ProviderCircuitOpenError:
            observe_provider(
                provider=self.provider,
                model=self.model,
                capability=self.capability,
                purpose=self.purpose,
                outcome="circuit_open",
                duration_seconds=time.perf_counter() - started,
            )
            raise
        try:
            result = await retry_async(operation, policy=self.policy)
        except BaseException as exc:
            if is_retryable_provider_error(exc):
                transition = await self.store.record_failure(self.route_id)
                if transition:
                    PROVIDER_CIRCUITS.labels(self.provider, self.model, transition).inc()
            observe_provider(
                provider=self.provider,
                model=self.model,
                capability=self.capability,
                purpose=self.purpose,
                outcome="error",
                duration_seconds=time.perf_counter() - started,
            )
            raise
        await self.store.record_success(self.route_id)
        if state == "half_open":
            PROVIDER_CIRCUITS.labels(self.provider, self.model, "closed").inc()
        observe_provider(
            provider=self.provider,
            model=self.model,
            capability=self.capability,
            purpose=self.purpose,
            outcome="completed",
            duration_seconds=time.perf_counter() - started,
        )
        return result

    async def _stream(self, operation: Callable[[], AsyncIterator[str]]) -> AsyncIterator[str]:
        started = time.perf_counter()
        try:
            state = await self.store.before_call(self.route_id)
        except ProviderCircuitOpenError:
            observe_provider(
                provider=self.provider,
                model=self.model,
                capability=self.capability,
                purpose=self.purpose,
                outcome="circuit_open",
                duration_seconds=time.perf_counter() - started,
            )
            raise
        emitted = False
        failures: list[BaseException] = []
        for attempt in range(1, self.policy.attempts + 1):
            try:
                attempt_stream = operation()
                async with aclosing(attempt_stream):
                    async for delta in attempt_stream:
                        emitted = True
                        yield delta
                await self.store.record_success(self.route_id)
                if state == "half_open":
                    PROVIDER_CIRCUITS.labels(self.provider, self.model, "closed").inc()
                observe_provider(
                    provider=self.provider,
                    model=self.model,
                    capability=self.capability,
                    purpose=self.purpose,
                    outcome="completed",
                    duration_seconds=time.perf_counter() - started,
                )
                return
            except BaseException as exc:
                # Once a caller has received content, a restart would duplicate or contradict it.
                if emitted or not is_retryable_provider_error(exc) or attempt >= self.policy.attempts:
                    if is_retryable_provider_error(exc):
                        transition = await self.store.record_failure(self.route_id)
                        if transition:
                            PROVIDER_CIRCUITS.labels(self.provider, self.model, transition).inc()
                    observe_provider(
                        provider=self.provider,
                        model=self.model,
                        capability=self.capability,
                        purpose=self.purpose,
                        outcome="stream_error",
                        duration_seconds=time.perf_counter() - started,
                    )
                    carry_attempt_failures(exc, failures)
                    raise
                failures.append(exc)
                delay = retry_after_seconds(exc, maximum=self.policy.retry_after_max_seconds)
                if delay is None:
                    delay = full_jitter_delay(self.policy, attempt)
                await asyncio.sleep(delay)


class ResilientLLM(_ResilientProvider):
    def __init__(self, delegate: LLMProvider, **kwargs: Any) -> None:
        super().__init__(capability="llm", **kwargs)
        self.delegate = delegate

    async def generate(self, messages: list[dict], **kwargs: Any) -> LLMResult:
        with provider_attempt_scope(self.route_id):
            return await self._call(lambda: self.delegate.generate(messages, **kwargs))

    async def stream(self, messages: list[dict], **kwargs: Any) -> AsyncIterator[str]:
        with provider_attempt_scope(self.route_id):
            resilient_stream = self._stream(
                lambda: self.delegate.stream(messages, **kwargs)
            )
            async with aclosing(resilient_stream):
                async for delta in resilient_stream:
                    yield delta


def _failover_reason(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    status = _http_status(exc)
    if status is not None:
        return f"http_{status}"
    return "transient"


class FailoverLLM:
    """Fail over across an ordered chain of standby providers before exposing errors."""

    def __init__(
        self,
        primary: LLMProvider,
        fallback: LLMProvider | None = None,
        *,
        primary_label: str,
        fallback_label: str | None = None,
        fallbacks: Sequence[tuple[LLMProvider, str]] | None = None,
    ) -> None:
        self.primary = primary
        self.primary_label = primary_label
        chain: list[tuple[LLMProvider, str]] = []
        if fallbacks is not None:
            chain.extend(fallbacks)
        elif fallback is not None:
            chain.append((fallback, fallback_label or "fallback"))
        if not chain:
            raise ValueError("FailoverLLM requires at least one fallback provider")
        self.fallbacks: tuple[tuple[LLMProvider, str], ...] = tuple(chain)
        self.fallback = self.fallbacks[0][0]
        self.fallback_label = self.fallbacks[0][1]

    async def generate(self, messages: list[dict], **kwargs: Any) -> LLMResult:
        candidates: list[tuple[LLMProvider, str]] = [
            (self.primary, self.primary_label),
            *self.fallbacks,
        ]
        for index, (provider, label) in enumerate(candidates):
            try:
                return await provider.generate(messages, **kwargs)
            except BaseException as exc:
                if index >= len(candidates) - 1 or not is_failover_provider_error(exc):
                    raise
                next_label = candidates[index + 1][1]
                reason = _failover_reason(exc)
                PROVIDER_FAILOVERS.labels(label, next_label, reason).inc()
                meter = current_execution_meter()
                if meter is not None:
                    meter.record_failover(capability="llm", from_route=label, to_route=next_label, reason=reason)
                logger.warning(
                    "LLM failover from %s to %s (%s)",
                    label,
                    next_label,
                    reason,
                )
        raise RuntimeError("unreachable")

    async def stream(self, messages: list[dict], **kwargs: Any) -> AsyncIterator[str]:
        candidates: list[tuple[LLMProvider, str]] = [
            (self.primary, self.primary_label),
            *self.fallbacks,
        ]
        for index, (provider, label) in enumerate(candidates):
            emitted = False
            try:
                stream = provider.stream(messages, **kwargs)
                async with aclosing(stream):
                    async for delta in stream:
                        emitted = True
                        yield delta
                return
            except BaseException as exc:
                if emitted or index >= len(candidates) - 1 or not is_failover_provider_error(exc):
                    raise
                next_label = candidates[index + 1][1]
                reason = _failover_reason(exc)
                PROVIDER_FAILOVERS.labels(label, next_label, reason).inc()
                meter = current_execution_meter()
                if meter is not None:
                    meter.record_failover(capability="llm", from_route=label, to_route=next_label, reason=reason)
                logger.warning(
                    "LLM stream failover from %s to %s (%s)",
                    label,
                    next_label,
                    reason,
                )


class FailoverReranker:
    """Fail over across an ordered chain of standby rerank providers."""

    def __init__(
        self,
        primary: RerankProvider,
        fallbacks: Sequence[tuple[RerankProvider, str]],
        *,
        primary_label: str,
    ) -> None:
        if not fallbacks:
            raise ValueError("FailoverReranker requires at least one fallback provider")
        self.primary = primary
        self.primary_label = primary_label
        self.fallbacks: tuple[tuple[RerankProvider, str], ...] = tuple(fallbacks)

    async def rerank(self, query: str, docs: list[str]) -> list[float]:
        candidates: list[tuple[RerankProvider, str]] = [
            (self.primary, self.primary_label),
            *self.fallbacks,
        ]
        for index, (provider, label) in enumerate(candidates):
            try:
                return await provider.rerank(query, docs)
            except BaseException as exc:
                if index >= len(candidates) - 1 or not is_failover_provider_error(exc):
                    raise
                next_label = candidates[index + 1][1]
                reason = _failover_reason(exc)
                PROVIDER_FAILOVERS.labels(label, next_label, reason).inc()
                meter = current_execution_meter()
                if meter is not None:
                    meter.record_failover(capability="rerank", from_route=label, to_route=next_label, reason=reason)
                logger.warning(
                    "Rerank failover from %s to %s (%s)",
                    label,
                    next_label,
                    reason,
                )
        raise RuntimeError("unreachable")


class ResilientEmbedding(_ResilientProvider):
    def __init__(self, delegate: EmbeddingProvider, **kwargs: Any) -> None:
        super().__init__(capability="embedding", **kwargs)
        self.delegate = delegate

    async def embed(self, texts: list[str]) -> list[list[float]]:
        with provider_attempt_scope(self.route_id):
            return await self._call(lambda: self.delegate.embed(texts))


class ResilientReranker(_ResilientProvider):
    def __init__(self, delegate: RerankProvider, **kwargs: Any) -> None:
        super().__init__(capability="rerank", **kwargs)
        self.delegate = delegate

    async def rerank(self, query: str, docs: list[str]) -> list[float]:
        with provider_attempt_scope(self.route_id):
            return await self._call(lambda: self.delegate.rerank(query, docs))


class ResilientOcr(_ResilientProvider):
    def __init__(self, delegate: OcrProvider, **kwargs: Any) -> None:
        super().__init__(capability="ocr", **kwargs)
        self.delegate = delegate

    async def extract_text(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        return await self._call(lambda: self.delegate.extract_text(image_bytes, filename=filename))


class ResilientVision(_ResilientProvider):
    def __init__(self, delegate: VisionProvider, **kwargs: Any) -> None:
        super().__init__(capability="vision", **kwargs)
        self.delegate = delegate

    async def describe_image(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        return await self._call(lambda: self.delegate.describe_image(image_bytes, filename=filename))
