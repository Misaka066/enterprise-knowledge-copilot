import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.providers.dev import DevLLM
from app.providers.ollama import OllamaEmbedding, OllamaLLM
from app.providers.registry import get_embedder, get_llm
from app.retrieval.pipeline import retrieve


class FakeEmbedder:
    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 0.0, 0.0] for _ in texts]


class ProviderRuntimeSettingsTest(unittest.IsolatedAsyncioTestCase):
    def test_get_llm_uses_runtime_provider_and_model(self) -> None:
        llm = get_llm({"llm_provider": "ollama", "llm_model": "qwen2.5"})

        self.assertIsInstance(llm, OllamaLLM)
        self.assertEqual("qwen2.5", llm.model)

    def test_get_llm_defaults_to_environment_settings_without_runtime_values(self) -> None:
        with (
            patch("app.providers.registry.settings.llm_provider", "dev"),
            patch("app.providers.registry.settings.llm_model", "dev-llm"),
        ):
            llm = get_llm()

        self.assertIsInstance(llm, DevLLM)

    def test_get_embedder_uses_runtime_provider_and_model(self) -> None:
        embedder = get_embedder({"embedding_provider": "ollama", "embedding_model": "nomic-embed-text"})

        self.assertIsInstance(embedder, OllamaEmbedding)
        self.assertEqual("nomic-embed-text", embedder.model)

    async def test_retrieve_passes_effective_settings_to_embedder_factory(self) -> None:
        runtime_settings = {
            "embedding_provider": "dev",
            "embedding_model": "runtime-embedding",
            "vector_top_k": 3,
            "keyword_top_k": 4,
            "rrf_k": 60,
            "rerank_top_k": 2,
        }
        embedder_factory = Mock(return_value=FakeEmbedder())

        with (
            patch(
                "app.retrieval.pipeline.get_effective_settings",
                new=AsyncMock(return_value=runtime_settings),
            ),
            patch("app.retrieval.pipeline.get_embedder", new=embedder_factory),
            patch("app.retrieval.pipeline.vector_search", new=AsyncMock(return_value=[])),
            patch("app.retrieval.pipeline.keyword_search", new=AsyncMock(return_value=[])),
            patch("app.retrieval.pipeline.rerank_candidates", new=AsyncMock(return_value=[])),
        ):
            result = await retrieve(SimpleNamespace(), "差旅报销", [uuid.uuid4()])

        self.assertEqual([], result)
        embedder_factory.assert_called_once_with(runtime_settings)


if __name__ == "__main__":
    unittest.main()
