import json
import unittest

import httpx

from app.providers.ark import ArkMultimodalEmbedding
from app.providers.openai_compatible import openai_embedding_payload


class VolcengineCodingEmbeddingPayloadTest(unittest.TestCase):
    def test_explicit_dimensions_are_only_added_when_requested(self) -> None:
        self.assertEqual(
            {
                "model": "doubao-embedding-vision",
                "input": ["ping"],
                "dimensions": 1024,
            },
            openai_embedding_payload(
                ["ping"], model="doubao-embedding-vision", dimensions=1024
            ),
        )
        self.assertEqual(
            {"model": "generic-embedding", "input": ["ping"]},
            openai_embedding_payload(["ping"], model="generic-embedding"),
        )


class ArkMultimodalEmbeddingTest(unittest.IsolatedAsyncioTestCase):
    async def test_embeds_each_chunk_independently_with_explicit_dimensions(self) -> None:
        requests: list[httpx.Request] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={"data": {"embedding": [0.1, 0.2]}, "usage": {"total_tokens": 2}},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            provider = ArkMultimodalEmbedding(
                base_url="https://ark.cn-beijing.volces.com/api/v3",
                api_key="secret",
                model="doubao-embedding-vision-251215",
                dimensions=2,
                client=client,
            )
            vectors = await provider.embed(["第一段", "第二段"])

        self.assertEqual([[0.1, 0.2], [0.1, 0.2]], vectors)
        self.assertEqual(2, len(requests))
        for request in requests:
            self.assertEqual("/api/v3/embeddings/multimodal", request.url.path)
            payload = json.loads(request.content)
            self.assertEqual(2, payload["dimensions"])
            self.assertEqual("text", payload["input"][0]["type"])

    async def test_rejects_dimension_mismatch(self) -> None:
        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": {"embedding": [0.1]}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            provider = ArkMultimodalEmbedding(
                base_url="https://ark.cn-beijing.volces.com/api/v3",
                api_key="secret",
                model="doubao-embedding-vision-251215",
                dimensions=2,
                client=client,
            )
            with self.assertRaisesRegex(ValueError, "dimension_mismatch"):
                await provider.embed(["文本"])


if __name__ == "__main__":
    unittest.main()
