"""火山方舟多模态向量接口适配器。"""

from __future__ import annotations

from typing import Any

import httpx


def ark_multimodal_embedding_payload(
    text: str, *, model: str, dimensions: int
) -> dict[str, Any]:
    return {
        "model": model,
        "encoding_format": "float",
        "input": [{"type": "text", "text": text}],
        "dimensions": dimensions,
    }


def parse_ark_multimodal_embedding(
    data: Any, *, expected_dimensions: int | None = None
) -> list[float]:
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        raise ValueError("ark_embedding_response_invalid")
    vector = data["data"].get("embedding")
    if not isinstance(vector, list) or not vector:
        raise ValueError("ark_embedding_response_invalid")
    try:
        parsed = [float(value) for value in vector]
    except (TypeError, ValueError) as exc:
        raise ValueError("ark_embedding_response_invalid") from exc
    if expected_dimensions and len(parsed) != expected_dimensions:
        raise ValueError("ark_embedding_dimension_mismatch")
    return parsed


class ArkMultimodalEmbedding:
    """Embed independent text chunks through Ark's multimodal endpoint."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        dimensions: int,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.dimensions = max(1, int(dimensions))
        self.client = client

    @property
    def endpoint(self) -> str:
        suffix = "/embeddings/multimodal"
        return self.base_url if self.base_url.endswith(suffix) else f"{self.base_url}{suffix}"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        owns_client = self.client is None
        client = self.client or httpx.AsyncClient(timeout=120)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        try:
            vectors: list[list[float]] = []
            # Ark returns one semantic vector for the multimodal input list, so
            # chunks must be submitted independently to preserve 1:1 ordering.
            for text in texts:
                response = await client.post(
                    self.endpoint,
                    headers=headers,
                    json=ark_multimodal_embedding_payload(
                        text, model=self.model, dimensions=self.dimensions
                    ),
                )
                response.raise_for_status()
                vectors.append(
                    parse_ark_multimodal_embedding(
                        response.json(), expected_dimensions=self.dimensions
                    )
                )
            return vectors
        finally:
            if owns_client:
                await client.aclose()
