"""DashScope (Alibaba Model Studio) compatible-mode embeddings: batch cap and dimensions."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import httpx

from app.providers.openai_compatible import (
    OpenAICompatibleEmbedding,
    embedding_batch_limit,
    is_dashscope_compatible_url,
)
from app.providers.registry import get_embedder


class DashScopeEmbeddingTest(unittest.IsolatedAsyncioTestCase):
    def test_recognises_compatible_mode_endpoints_only(self) -> None:
        self.assertTrue(is_dashscope_compatible_url("https://dashscope.aliyuncs.com/compatible-mode/v1"))
        self.assertTrue(is_dashscope_compatible_url("https://gateway.example/compatible-mode/v1/"))
        self.assertFalse(is_dashscope_compatible_url("https://api.openai.com/v1"))
        self.assertEqual(10, embedding_batch_limit("https://dashscope.aliyuncs.com/compatible-mode/v1"))
        self.assertEqual(8, embedding_batch_limit("https://ark.cn-beijing.volces.com/api/coding/v3"))
        self.assertIsNone(embedding_batch_limit("https://embed.example/v1"))

    def test_registry_caps_batches_and_pins_dimensions(self) -> None:
        embedder = get_embedder(
            {
                "embedding_provider": "openai",
                "embedding_model": "qwen-embedding",
                "embedding_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "embedding_api_key": "embed-key",
                "embedding_dim": 1024,
                "provider_resilience_enabled": False,
            }
        )
        delegate = embedder.delegate
        self.assertIsInstance(delegate, OpenAICompatibleEmbedding)
        self.assertEqual(10, delegate.max_batch)
        self.assertEqual(1024, delegate.dimensions)

    async def test_large_inputs_are_split_and_returned_in_order(self) -> None:
        sizes: list[int] = []

        async def fake_post(_client, url, *, headers, json):
            sizes.append(len(json["input"]))
            self.assertEqual(1024, json["dimensions"])
            data = [{"embedding": [float(text[1:])] * 1024} for text in json["input"]]
            return httpx.Response(200, json={"data": data}, request=httpx.Request("POST", url))

        embedder = OpenAICompatibleEmbedding(
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "k",
            "qwen-embedding",
            dimensions=1024,
            max_batch=10,
        )
        with patch.object(httpx.AsyncClient, "post", new=fake_post):
            vectors = await embedder.embed([f"t{i}" for i in range(23)])
        self.assertEqual([10, 10, 3], sizes)
        self.assertEqual([float(i) for i in range(23)], [vector[0] for vector in vectors])

    async def test_a_short_response_is_rejected(self) -> None:
        async def fake_post(_client, url, *, headers, json):
            return httpx.Response(
                200, json={"data": [{"embedding": [0.0] * 4}]}, request=httpx.Request("POST", url)
            )

        embedder = OpenAICompatibleEmbedding("https://embed.example/v1", "k", "m")
        with patch.object(httpx.AsyncClient, "post", new=fake_post):
            with self.assertRaises(Exception) as caught:
                await embedder.embed(["a", "b"])
        self.assertIn("missing_embeddings", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
