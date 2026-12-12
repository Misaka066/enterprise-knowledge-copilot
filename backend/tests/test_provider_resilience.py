import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.config import settings
from app.providers.base import LLMResult
from app.providers.resilience import (
    FailoverLLM,
    FailoverReranker,
    ProviderCircuitOpenError,
    ProviderCircuitStore,
    ProviderRuntimeRegistry,
    ResilientLLM,
    RetryPolicy,
    full_jitter_delay,
    is_failover_provider_error,
    is_retryable_provider_error,
    retry_after_seconds,
    retry_async,
)


class _MemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def exists(self, key: str) -> int:
        return int(key in self.values)

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def incr(self, key: str) -> int:
        self.values[key] = str(int(self.values.get(key, "0")) + 1)
        return int(self.values[key])

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.values

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for key in keys:
            if key in self.values:
                deleted += 1
                del self.values[key]
        return deleted


class _Store:
    def __init__(self) -> None:
        self.calls = 0
        self.successes = 0
        self.failures = 0

    async def before_call(self, route: str) -> str:
        self.calls += 1
        return "closed"

    async def record_success(self, route: str) -> None:
        self.successes += 1

    async def record_failure(self, route: str):
        self.failures += 1
        return None

    async def snapshot(self, route: str):
        return {"state": "closed", "retry_after_seconds": 0, "backend": "memory"}


class _FailsBeforeFirstDelta:
    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, messages, **kwargs):
        return LLMResult("ok")

    async def stream(self, messages, **kwargs):
        self.calls += 1
        if self.calls == 1:
            raise httpx.ConnectError("network")
        yield "recovered"


class _FailsAfterFirstDelta:
    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, messages, **kwargs):
        return LLMResult("ok")

    async def stream(self, messages, **kwargs):
        self.calls += 1
        yield "partial"
        raise httpx.ReadTimeout("connection dropped")


class _AlwaysUnavailable:
    async def generate(self, messages, **kwargs):
        raise httpx.ConnectError("primary unavailable")

    async def stream(self, messages, **kwargs):
        raise httpx.ConnectError("primary unavailable")
        yield "unreachable"


class _Fallback:
    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, messages, **kwargs):
        self.calls += 1
        return LLMResult("fallback")

    async def stream(self, messages, **kwargs):
        self.calls += 1
        yield "fallback"


class ProviderResilienceTest(unittest.IsolatedAsyncioTestCase):
    def test_full_jitter_stays_inside_exponential_ceiling(self) -> None:
        policy = RetryPolicy(attempts=3, base_seconds=0.25, max_seconds=2.0)

        self.assertEqual(0.0, full_jitter_delay(policy, 1, rand=lambda: 0.0))
        self.assertEqual(0.25, full_jitter_delay(policy, 1, rand=lambda: 1.0))
        self.assertEqual(1.0, full_jitter_delay(policy, 3, rand=lambda: 1.0))
        self.assertEqual(2.0, full_jitter_delay(policy, 6, rand=lambda: 1.0))

    def test_retry_after_is_capped_at_five_seconds(self) -> None:
        request = httpx.Request("GET", "https://provider.invalid/models")
        response = httpx.Response(429, headers={"Retry-After": "30"}, request=request)
        error = httpx.HTTPStatusError("rate limited", request=request, response=response)

        self.assertTrue(is_retryable_provider_error(error))
        self.assertEqual(5.0, retry_after_seconds(error))

    async def test_retry_replays_only_transient_provider_errors(self) -> None:
        attempts = 0
        delays: list[float] = []

        async def operation() -> str:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise httpx.ConnectError("temporary")
            return "ok"

        async def sleep(value: float) -> None:
            delays.append(value)

        result = await retry_async(
            operation,
            policy=RetryPolicy(attempts=3, base_seconds=0.25, max_seconds=2.0),
            sleep=sleep,
            rand=lambda: 1.0,
        )

        self.assertEqual("ok", result)
        self.assertEqual(3, attempts)
        self.assertEqual([0.25, 0.5], delays)

    async def test_offline_policy_honors_long_provider_retry_after(self):
        request = httpx.Request("POST", "https://provider.invalid/chat/completions")
        error = httpx.HTTPStatusError("busy", request=request,
            response=httpx.Response(504, headers={"Retry-After": "120"}, request=request))
        call = AsyncMock(side_effect=[error, "ok"])
        sleep = AsyncMock()
        result = await retry_async(call, policy=RetryPolicy.from_runtime({
            "provider_retry_attempts": 2, "provider_retry_after_max_seconds": 120,
        }), sleep=sleep)
        self.assertEqual("ok", result)
        sleep.assert_awaited_once_with(120.0)

    async def test_circuit_opens_after_threshold_and_only_closes_after_success(self) -> None:
        store = ProviderCircuitStore("redis://unused")
        store._redis = _MemoryRedis()  # type: ignore[assignment]
        route = "openai:primary:llm"
        with patch.multiple(
            settings,
            provider_circuit_failure_threshold=2,
            provider_circuit_window_seconds=60,
            provider_circuit_open_seconds=30,
            provider_circuit_max_open_seconds=300,
        ):
            self.assertIsNone(await store.record_failure(route))
            self.assertEqual("open", await store.record_failure(route))
            with self.assertRaises(ProviderCircuitOpenError):
                await store.before_call(route)
            await store.record_success(route)
            self.assertEqual("closed", await store.before_call(route))

    async def test_stream_retries_only_before_first_delta(self) -> None:
        delegate = _FailsBeforeFirstDelta()
        store = _Store()
        llm = ResilientLLM(
            delegate,
            provider="openai",
            model="primary",
            purpose="chat",
            store=store,
            policy=RetryPolicy(attempts=2, base_seconds=0.0, max_seconds=0.0),
        )

        values = [item async for item in llm.stream([])]

        self.assertEqual(["recovered"], values)
        self.assertEqual(2, delegate.calls)
        self.assertEqual(1, store.successes)

    async def test_stream_never_replays_after_first_delta(self) -> None:
        delegate = _FailsAfterFirstDelta()
        store = _Store()
        llm = ResilientLLM(
            delegate,
            provider="openai",
            model="primary",
            purpose="chat",
            store=store,
            policy=RetryPolicy(attempts=3, base_seconds=0.0, max_seconds=0.0),
        )

        observed: list[str] = []
        with self.assertRaises(httpx.ReadTimeout):
            async for value in llm.stream([]):
                observed.append(value)

        self.assertEqual(["partial"], observed)
        self.assertEqual(1, delegate.calls)
        self.assertEqual(1, store.failures)

    async def test_llm_fails_over_only_before_output(self) -> None:
        fallback = _Fallback()
        llm = FailoverLLM(
            _AlwaysUnavailable(),
            fallback,
            primary_label="openai:primary",
            fallback_label="openai:standby",
        )

        result = await llm.generate([])
        streamed = [value async for value in llm.stream([])]

        self.assertEqual("fallback", result.content)
        self.assertEqual(["fallback"], streamed)
        self.assertEqual(2, fallback.calls)

    async def test_llm_failover_chain_handles_auth_balance_and_missing_model_errors(self) -> None:
        class _StatusErrorLLM:
            def __init__(self, status_code: int) -> None:
                self.status_code = status_code
                self.calls = 0

            def _exc(self) -> httpx.HTTPStatusError:
                req = httpx.Request("POST", "https://provider.test/v1/chat/completions")
                resp = httpx.Response(self.status_code, request=req)
                return httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=resp)

            async def generate(self, messages, **kwargs):
                self.calls += 1
                raise self._exc()

            async def stream(self, messages, **kwargs):
                self.calls += 1
                raise self._exc()
                yield ""  # pragma: no cover

        primary = _AlwaysUnavailable()
        standby_auth = _StatusErrorLLM(401)
        standby_balance = _StatusErrorLLM(402)
        standby_ok = _Fallback()
        llm = FailoverLLM(
            primary,
            fallbacks=[
                (standby_auth, "openai:standby-1"),
                (standby_balance, "openai:standby-2"),
                (standby_ok, "openai:standby-3"),
            ],
            primary_label="openai:primary",
        )

        result = await llm.generate([])
        streamed = [value async for value in llm.stream([])]

        self.assertEqual("fallback", result.content)
        self.assertEqual(["fallback"], streamed)
        self.assertEqual(2, standby_auth.calls)
        self.assertEqual(2, standby_balance.calls)
        self.assertEqual(2, standby_ok.calls)

    async def test_llm_failover_does_not_mask_client_400_errors(self) -> None:
        req = httpx.Request("POST", "https://provider.test/v1/chat/completions")
        bad_req = httpx.HTTPStatusError("400", request=req, response=httpx.Response(400, request=req))
        self.assertFalse(is_failover_provider_error(bad_req))

        class _BadRequestLLM:
            async def generate(self, messages, **kwargs):
                raise bad_req

            async def stream(self, messages, **kwargs):
                raise bad_req
                yield ""  # pragma: no cover

        fallback = _Fallback()
        llm = FailoverLLM(
            _BadRequestLLM(),
            fallback,
            primary_label="openai:primary",
            fallback_label="openai:standby",
        )

        with self.assertRaises(httpx.HTTPStatusError):
            await llm.generate([])
        self.assertEqual(0, fallback.calls)

    async def test_reranker_failover_chain_switches_to_standby(self) -> None:
        class _BrokenReranker:
            async def rerank(self, query, docs):
                raise httpx.ReadTimeout("timeout")

        class _OkReranker:
            def __init__(self) -> None:
                self.calls = 0

            async def rerank(self, query, docs):
                self.calls += 1
                return [0.9, 0.2]

        standby = _OkReranker()
        reranker = FailoverReranker(
            _BrokenReranker(),
            [(standby, "api:rerank-standby")],
            primary_label="api:rerank-primary",
        )
        scores = await reranker.rerank("q", ["a", "b"])
        self.assertEqual([0.9, 0.2], scores)
        self.assertEqual(1, standby.calls)

    def test_registry_builds_multi_provider_failover_with_isolated_routes(self) -> None:
        from app.providers.registry import get_llm, get_reranker

        runtime = {
            "provider_resilience_enabled": True,
            "llm_provider": "openai",
            "llm_model": "primary-llm",
            "llm_base_url": "https://primary.test/v1",
            "llm_api_key": "sk-1",
            "llm_connection_id": "conn-primary",
            "llm_fallbacks": [
                {
                    "llm_provider": "openai",
                    "llm_model": "backup-1",
                    "llm_base_url": "https://backup1.test/v1",
                    "llm_api_key": "sk-2",
                    "llm_connection_id": "conn-backup-1",
                },
                {
                    "llm_provider": "ollama",
                    "llm_model": "backup-2",
                    "llm_base_url": "http://localhost:11434",
                    "llm_api_key": "",
                    "llm_connection_id": "conn-backup-2",
                },
            ],
            "rerank_provider": "api",
            "rerank_model": "rerank-primary",
            "rerank_base_url": "https://rerank1.test/v1",
            "rerank_api_key": "rk-1",
            "rerank_connection_id": "conn-r1",
            "rerank_fallbacks": [
                {
                    "rerank_provider": "api",
                    "rerank_model": "rerank-backup",
                    "rerank_base_url": "https://rerank2.test/v1",
                    "rerank_api_key": "rk-2",
                    "rerank_connection_id": "conn-r2",
                },
            ],
        }
        llm = get_llm(runtime)
        self.assertIsInstance(llm, FailoverLLM)
        self.assertEqual(2, len(llm.fallbacks))
        self.assertEqual("conn-primary:primary-llm:llm", llm.primary.route_id)
        self.assertEqual("conn-backup-1:backup-1:llm", llm.fallbacks[0][0].route_id)
        self.assertEqual("conn-backup-2:backup-2:llm", llm.fallbacks[1][0].route_id)

        reranker = get_reranker(runtime)
        self.assertIsInstance(reranker, FailoverReranker)
        self.assertEqual(1, len(reranker.fallbacks))
        self.assertEqual("conn-r1:rerank-primary:rerank", reranker.primary.route_id)
        self.assertEqual("conn-r2:rerank-backup:rerank", reranker.fallbacks[0][0].route_id)

    async def test_runtime_health_hashes_route_and_uses_metadata_probe_without_exposing_credentials(self) -> None:
        store = _Store()
        registry = ProviderRuntimeRegistry(store=store)
        probe = AsyncMock(return_value="ok")
        registry.register(
            provider="openai",
            model="gpt-test",
            capability="llm",
            purpose="chat",
            route_id="https://secret-provider.example/v1:credential:route",
            metadata_probe=probe,
        )

        await registry.probe_all()
        routes = await registry.snapshot()

        probe.assert_awaited_once()
        self.assertEqual("ok", routes[0]["metadata_state"])
        self.assertEqual("closed", routes[0]["circuit"]["state"])
        self.assertIn("route_hash", routes[0])
        self.assertNotIn("secret-provider", str(routes))
        self.assertNotIn("credential", str(routes))


class RouteIsolationTest(unittest.TestCase):
    """熔断路由键必须按能力隔离:embedding 熔断不得波及 chat(M1 回归)。"""

    def test_llm_connection_id_never_leaks_into_other_capability_routes(self) -> None:
        from app.providers.registry import _route_id

        # 标准生产配置:仅配置了 LLM 连接;各能力 runtime 合并进同一 dict。
        runtime = {
            "provider_connection_id": "conn-llm",
            "llm_connection_id": "conn-llm",
        }
        llm_route = _route_id(runtime, "openai", "gpt-test", "llm")
        embedding_route = _route_id(runtime, "openai", "embed-test", "embedding")
        rerank_route = _route_id(runtime, "api", "rerank-test", "rerank")

        self.assertEqual("conn-llm:gpt-test:llm", llm_route)
        self.assertEqual("openai:embed-test:embedding", embedding_route)
        self.assertEqual("api:rerank-test:rerank", rerank_route)
        self.assertEqual(3, len({llm_route, embedding_route, rerank_route}))

    def test_shared_connection_still_gets_capability_scoped_routes(self) -> None:
        from app.providers.registry import _route_id

        runtime = {
            "provider_connection_id": "conn-1",
            "llm_connection_id": "conn-1",
            "embedding_connection_id": "conn-1",
        }
        self.assertNotEqual(
            _route_id(runtime, "openai", "gpt-test", "llm"),
            _route_id(runtime, "openai", "embed-test", "embedding"),
        )


if __name__ == "__main__":
    unittest.main()
