"""Ollama 本地模型实现(可选)。仅 stub 关键方法,W2/W5 按需完善。"""
from collections.abc import AsyncIterator

import httpx

from app.providers.base import LLMResult, report_stream_state


class OllamaLLM:
    def __init__(self, base_url: str, model: str, max_output_tokens: int = 2048):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.max_output_tokens = max(1, int(max_output_tokens))

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        requested = int(kwargs.pop("max_tokens", self.max_output_tokens))
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": {"num_predict": min(self.max_output_tokens, max(1, requested))},
        }
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(f"{self.base_url}/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()
        return LLMResult(content=data["message"]["content"], raw=data)

    async def stream(self, messages: list[dict], **kwargs) -> AsyncIterator[str]:
        requested = int(kwargs.pop("max_tokens", self.max_output_tokens))
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "options": {"num_predict": min(self.max_output_tokens, max(1, requested))},
        }
        async with httpx.AsyncClient(timeout=120) as client:
            async with client.stream("POST", f"{self.base_url}/api/chat", json=payload) as resp:
                resp.raise_for_status()
                import json

                report_stream_state(kind="ndjson", completed=False)
                saw_stream_event = False
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                        msg = event.get("message", {}).get("content")
                        if event.get("done") is False:
                            saw_stream_event = True
                        completed = event.get("done") is True
                        # One complete JSON response is also accepted by this parser.
                        # A done:false event supplies evidence that it really streamed.
                        report_stream_state(
                            kind="json" if completed and not saw_stream_event else "ndjson",
                            completed=completed,
                        )
                        if msg:
                            yield msg
                    except json.JSONDecodeError:
                        continue


class OllamaEmbedding:
    def __init__(self, base_url: str, model: str):
        self.base_url = base_url.rstrip("/")
        self.model = model

    async def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        async with httpx.AsyncClient(timeout=120) as client:
            for text in texts:
                resp = await client.post(
                    f"{self.base_url}/api/embeddings", json={"model": self.model, "prompt": text}
                )
                resp.raise_for_status()
                out.append(resp.json()["embedding"])
        return out
