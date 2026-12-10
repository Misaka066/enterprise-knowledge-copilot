import asyncio
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.config import settings
from app.services.demo_service import (
    bootstrap_demo_data,
    configured_demo_email,
    demo_runtime_settings,
    load_demo_documents,
)


class DemoRuntimeSettingsTest(unittest.TestCase):
    def test_demo_corpus_is_multi_document_and_answers_vpn_purpose(self) -> None:
        documents = dict(load_demo_documents())

        self.assertEqual(5, len(documents))
        self.assertIn("vpn-quick-guide.md", documents)
        vpn_guide = documents["vpn-quick-guide.md"].decode("utf-8")
        self.assertIn("VPN 是什么", vpn_guide)
        self.assertIn("员工使用 VPN 可以", vpn_guide)
        self.assertIn("VPN 不是完整的安全保证", vpn_guide)

    def test_demo_corpus_has_one_canonical_high_priority_vpn_sla(self) -> None:
        corpus = "\n".join(
            data.decode("utf-8") for _, data in load_demo_documents()
        )

        self.assertIn(
            "影响多人正常工作的 VPN 故障按 P1 处理，目标是在 15 分钟内首次响应",
            corpus,
        )
        self.assertIsNone(
            re.search(r"高优先级 VPN 故障.{0,40}30 分钟", corpus)
        )

    def test_demo_email_must_be_accepted_by_the_user_response_schema(self) -> None:
        with patch.object(settings, "demo_email", "demo@enterprise-knowledge.local"):
            self.assertIsNone(configured_demo_email())
        with patch.object(settings, "demo_email", "demo@example.com"):
            self.assertEqual("demo@example.com", configured_demo_email())

    def test_demo_runtime_uses_local_providers_without_mutating_operator_settings(self) -> None:
        operator_runtime = {
            "llm_provider": "openai",
            "llm_model": "paid-model",
            "llm_api_key": "operator-secret",
            "router_provider": "ollama",
            "router_model": "qwen3:4b",
            "router_base_url": "http://localhost:11434",
            "router_api_key": "router-secret",
            "embedding_provider": "openai",
            "embedding_model": "paid-embedding",
            "embedding_api_key": "embedding-secret",
            "llm_fallback": {"llm_provider": "openai", "llm_model": "backup"},
            "approved_price_quotes": {"quote": {"id": "not-used"}},
            "embedding_dim": 1024,
        }

        demo_runtime = demo_runtime_settings(operator_runtime)

        self.assertEqual("dev", demo_runtime["llm_provider"])
        self.assertEqual("dev-llm", demo_runtime["llm_model"])
        self.assertEqual("dev", demo_runtime["embedding_provider"])
        self.assertEqual("dev-embedding", demo_runtime["embedding_model"])
        self.assertEqual("", demo_runtime["llm_api_key"])
        self.assertEqual("", demo_runtime["router_provider"])
        self.assertEqual("", demo_runtime["router_model"])
        self.assertEqual("", demo_runtime["router_base_url"])
        self.assertEqual("", demo_runtime["router_api_key"])
        self.assertEqual("", demo_runtime["embedding_api_key"])
        self.assertNotIn("llm_fallback", demo_runtime)
        self.assertNotIn("approved_price_quotes", demo_runtime)
        self.assertEqual("openai", operator_runtime["llm_provider"])
        self.assertEqual("operator-secret", operator_runtime["llm_api_key"])

    def test_demo_runtime_preserves_real_providers_when_enabled(self) -> None:
        operator_runtime = {
            "llm_provider": "openai",
            "llm_model": "deepseek-v4.1-flash-1017",
            "llm_api_key": "operator-secret",
            "embedding_provider": "openai",
            "embedding_model": "qwen3.7-text-embedding-flash",
            "embedding_api_key": "embedding-secret",
            "llm_fallback": {"llm_provider": "openai", "llm_model": "deepseek-v4.1"},
            "approved_price_quotes": {"quote": {"id": "approved-1"}},
            "embedding_dim": 1024,
        }

        with patch.object(settings, "demo_use_real_provider", True):
            demo_runtime = demo_runtime_settings(operator_runtime)

        self.assertEqual("openai", demo_runtime["llm_provider"])
        self.assertEqual("deepseek-v4.1-flash-1017", demo_runtime["llm_model"])
        self.assertEqual("openai", demo_runtime["embedding_provider"])
        self.assertEqual("qwen3.7-text-embedding-flash", demo_runtime["embedding_model"])
        self.assertEqual(operator_runtime["llm_fallback"], demo_runtime["llm_fallback"])
        self.assertEqual(
            operator_runtime["approved_price_quotes"],
            demo_runtime["approved_price_quotes"],
        )
        self.assertIsNot(operator_runtime, demo_runtime)


class DemoBootstrapLockTest(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_bootstraps_are_serialized(self) -> None:
        active = 0
        maximum_active = 0

        async def locked_bootstrap(db):
            nonlocal active, maximum_active
            active += 1
            maximum_active = max(maximum_active, active)
            await asyncio.sleep(0)
            active -= 1
            return {"user_id": str(id(db))}

        with (
            patch.object(settings, "demo_bootstrap_enabled", True),
            patch(
                "app.services.demo_service.engine",
                SimpleNamespace(dialect=SimpleNamespace(name="sqlite")),
            ),
            patch(
                "app.services.demo_service._bootstrap_demo_data_locked",
                side_effect=locked_bootstrap,
            ),
        ):
            await asyncio.gather(
                bootstrap_demo_data(SimpleNamespace()),
                bootstrap_demo_data(SimpleNamespace()),
            )

        self.assertEqual(1, maximum_active)


if __name__ == "__main__":
    unittest.main()
