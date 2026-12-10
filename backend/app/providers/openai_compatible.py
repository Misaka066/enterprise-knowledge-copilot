"""OpenAI 兼容接口实现(适用于 OpenAI / 任意兼容网关 / 部分本地服务)。"""
import base64
import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import contextmanager, aclosing
from contextvars import ContextVar

import httpx

from app.providers.base import (
    LLMResult,
    ProviderInvalidResponseError,
    report_call_usage,
    report_stream_state,
    report_stream_usage,
    collect_stream_usage,
)


_llm_http_hooks: ContextVar[dict | None] = ContextVar("llm_http_hooks", default=None)

# Base URLs whose relay rejected ``stream_options``; their streams fall back
# to the ledger's local estimate for the rest of the process.
_NO_STREAM_USAGE: set[str] = set()


@contextmanager
def use_llm_http_hooks(hooks: dict):
    """Scope evaluation request pacing to this task, including provider retries."""
    token = _llm_http_hooks.set(hooks)
    try:
        yield
    finally:
        _llm_http_hooks.reset(token)


def _looks_like_html(text: str) -> bool:
    return text.lstrip("\ufeff \t\r\n")[:15].lower().startswith(("<!doctype html", "<html"))


def _json_body(resp: httpx.Response) -> dict:
    """The decoded JSON object of a successful response.

    Some relays answer 200 with an HTML maintenance page; that and any other
    non-JSON body is a provider failure, never an empty model answer. The body
    decides, not the Content-Type: a valid JSON answer mislabelled text/html
    is still an answer, and only an unparseable HTML document is a gateway page.
    """

    try:
        data = resp.json()
    except ValueError as exc:
        if _looks_like_html(resp.text):
            raise ProviderInvalidResponseError("gateway_html_page", gateway_page=True) from exc
        raise ProviderInvalidResponseError("non_json_body") from exc
    if not isinstance(data, dict):
        raise ProviderInvalidResponseError("unexpected_body")
    return data


def _int(value: object) -> int:
    try:
        return max(0, int(value))  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


def usage_counts(usage: object) -> tuple[int, int, int, int]:
    """(input, output, cache read, cache write) tokens from an OpenAI-style usage.

    Input includes the cached parts, as OpenAI-compatible APIs report it.
    Cache reads come as ``prompt_tokens_details.cached_tokens`` (OpenAI and
    most relays) or ``prompt_cache_hit_tokens`` (DeepSeek); cache writes as
    ``prompt_tokens_details.cache_creation_tokens`` or
    ``cache_creation_input_tokens`` where a relay forwards them. Output
    includes reasoning tokens.
    """

    if not isinstance(usage, dict):
        return 0, 0, 0, 0
    details = usage.get("prompt_tokens_details")
    details = details if isinstance(details, dict) else {}
    token_in = _int(usage.get("prompt_tokens"))
    cache_read = _int(details.get("cached_tokens")) or _int(usage.get("prompt_cache_hit_tokens"))
    cache_read = cache_read or _int(usage.get("cache_read_input_tokens"))
    cache_write = _int(details.get("cache_creation_tokens")) or _int(
        usage.get("cache_creation_input_tokens")
    )
    # A relay that reports cached parts outside prompt_tokens must not make
    # the uncached remainder negative.
    token_in = max(token_in, cache_read + cache_write)
    token_out = _int(usage.get("completion_tokens"))
    # Some Grok relays exclude reasoning from completion_tokens but include it
    # in total_tokens. Standard OpenAI totals already include reasoning in the
    # completion count; taking the maximum avoids charging it twice.
    if "prompt_tokens" in usage and "total_tokens" in usage:
        token_out = max(token_out, _int(usage.get("total_tokens")) - _int(usage.get("prompt_tokens")))
    return token_in, token_out, cache_read, cache_write


def _chat_result(data: dict, *, empty_content: str | None = None) -> LLMResult:
    choices = data.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    message = first.get("message") if isinstance(first, dict) else None
    if not isinstance(message, dict) or "content" not in message:
        raise ProviderInvalidResponseError("error_body" if "error" in data else "missing_choices")
    token_in, token_out, cache_read, cache_write = usage_counts(data.get("usage"))
    content = message["content"]
    if content is None and empty_content is not None:
        content = empty_content
    return LLMResult(
        content=content,
        token_in=token_in,
        token_out=token_out,
        raw=data,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )


def _image_mime(filename: str) -> str:
    lower = (filename or "").lower()
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".webp"):
        return "image/webp"
    if lower.endswith(".gif"):
        return "image/gif"
    return "image/jpeg"


class OpenAICompatibleLLM:
    def __init__(
        self, base_url: str, api_key: str, model: str, max_output_tokens: int = 2048,
        thinking_type: str | None = None,
        enforce_model_identity: bool = False,
        enforce_exact_model_identity: bool = False,
        reasoning_effort: str | None = None,
        timeout_seconds: float = 120,
        stream_generate: bool = False,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.max_output_tokens = max(1, int(max_output_tokens))
        self.thinking_type = thinking_type
        self.enforce_model_identity = enforce_model_identity
        self.enforce_exact_model_identity = enforce_exact_model_identity
        self.reasoning_effort = reasoning_effort
        self.timeout_seconds = timeout_seconds
        self.stream_generate = stream_generate

    def _validate_model_identity(self, body: object) -> None:
        if self.enforce_exact_model_identity:
            from app.providers.base import ProviderModelMismatchError
            if not isinstance(body, dict) or str(body.get("model", "")).rsplit("/", 1)[-1] != self.model:
                raise ProviderModelMismatchError()
        if not self.enforce_model_identity or not isinstance(body, dict) or not body.get("model"):
            return
        from app.evaluation.provenance import model_family
        from app.providers.base import ProviderModelMismatchError
        if model_family(str(body["model"])) != model_family(self.model):
            raise ProviderModelMismatchError()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        if self.stream_generate:
            metadata: dict = {}
            with collect_stream_usage() as usage:
                async with asyncio.timeout(self.timeout_seconds):
                    async with aclosing(self._stream(messages, metadata=metadata, **kwargs)) as stream:
                        pieces = [part async for part in stream]
            if not usage.stream_state or not usage.stream_state.completed:
                raise ProviderInvalidResponseError("incomplete_stream")
            if not metadata.pop("_response_seen", False):
                raise ProviderInvalidResponseError("missing_choices")
            self._validate_model_identity(metadata)
            content = "".join(pieces)
            metadata["choices"] = [{"message": {"content": content},
                                    "finish_reason": metadata.pop("finish_reason", None)}]
            return LLMResult(content=content, token_in=usage.token_in, token_out=usage.token_out,
                             cache_read_tokens=usage.cache_read_tokens,
                             cache_write_tokens=usage.cache_write_tokens, raw=metadata)
        requested = int(kwargs.pop("max_tokens", self.max_output_tokens))
        payload = {
            **({"reasoning_effort": self.reasoning_effort} if self.reasoning_effort else {}),
            **({"thinking": {"type": self.thinking_type}} if self.thinking_type else {}),
            "model": self.model,
            "messages": messages,
            "stream": False,
            **kwargs,
            "max_tokens": min(self.max_output_tokens, max(1, requested)),
        }
        async with httpx.AsyncClient(timeout=self.timeout_seconds, event_hooks=_llm_http_hooks.get()) as client:
            resp = await client.post(
                f"{self.base_url}/chat/completions", headers=self._headers(), json=payload
            )
            resp.raise_for_status()
            data = _json_body(resp)
            self._validate_model_identity(data)
        return _chat_result(data)

    async def stream(self, messages: list[dict], **kwargs) -> AsyncIterator[str]:
        async with aclosing(self._stream(messages, **kwargs)) as stream:
            async for part in stream:
                yield part

    async def _stream(self, messages: list[dict], *, metadata: dict | None = None, **kwargs) -> AsyncIterator[str]:
        requested = int(kwargs.pop("max_tokens", self.max_output_tokens))
        payload = {
            **({"reasoning_effort": self.reasoning_effort} if self.reasoning_effort else {}),
            **({"thinking": {"type": self.thinking_type}} if self.thinking_type else {}),
            "model": self.model,
            "messages": messages,
            "stream": True,
            **kwargs,
            "max_tokens": min(self.max_output_tokens, max(1, requested)),
        }
        # Ask for the final usage event so the ledger records the provider's
        # own counts (reasoning and cached tokens included) instead of a local
        # estimate. A relay that rejects the option is asked once without it.
        ask_usage = "stream_options" not in payload and self.base_url not in _NO_STREAM_USAGE
        if ask_usage:
            payload["stream_options"] = {"include_usage": True}
        async with httpx.AsyncClient(timeout=self.timeout_seconds, event_hooks=_llm_http_hooks.get()) as client:
            async with client.stream(
                "POST", f"{self.base_url}/chat/completions", headers=self._headers(), json=payload
            ) as resp:
                rejected_option = False
                if ask_usage and resp.status_code == 400:
                    body = (await resp.aread()).decode("utf-8", errors="replace")
                    rejected_option = "stream_options" in body or "include_usage" in body
                if not rejected_option:
                    resp.raise_for_status()
                    async for delta in self._events(resp, metadata=metadata):
                        yield delta
                    return
            _NO_STREAM_USAGE.add(self.base_url)
            payload.pop("stream_options", None)
            async with client.stream(
                "POST", f"{self.base_url}/chat/completions", headers=self._headers(), json=payload
            ) as resp:
                resp.raise_for_status()
                async for delta in self._events(resp, metadata=metadata):
                    yield delta

    async def _events(self, resp: httpx.Response, *, metadata: dict | None = None) -> AsyncIterator[str]:
        # EOF / finish_reason / usage alone cannot prove the SSE response ended.
        # Keep their existing output and billing behavior; only timing uses this evidence.
        report_stream_state(kind="sse", completed=False)
        saw_event = False
        usage: object = None
        plain_lines: list[str] = []
        async for line in resp.aiter_lines():
            line = line.lstrip("\ufeff")
            if not line.startswith("data:"):
                if not saw_event:
                    first_content = not any(seen.strip() for seen in plain_lines)
                    if first_content and _looks_like_html(line):
                        raise ProviderInvalidResponseError(
                            "gateway_html_page", gateway_page=True
                        )
                    if len(plain_lines) < 2000:
                        plain_lines.append(line)
                continue
            saw_event = True
            chunk = line[len("data:"):].strip()
            if chunk == "[DONE]":
                report_stream_state(kind="sse", completed=True)
                break
            # 解析增量;调用方负责拼接
            try:
                event = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("error"):
                raise ProviderInvalidResponseError("stream_error_event")
            self._validate_model_identity(event)
            if metadata is not None and isinstance(event, dict):
                for key in ("id", "model", "usage"):
                    if key in event:
                        metadata[key] = event[key]
                choices = event.get("choices")
                if choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta")
                    if isinstance(delta, dict) and "content" in delta:
                        metadata["_response_seen"] = True
                    if choices[0].get("finish_reason"):
                        metadata["finish_reason"] = choices[0]["finish_reason"]
            if isinstance(event, dict) and isinstance(event.get("usage"), dict):
                # The usage event has no choices; some relays repeat a running
                # total on every chunk, so the last one wins.
                usage = event["usage"]
            try:
                delta = event["choices"][0]["delta"].get("content")
            except (KeyError, IndexError, TypeError, AttributeError):
                continue
            if delta:
                yield delta
        # A 200 without a single SSE event is a failure, not an empty
        # answer — unless the relay ignored stream=true and sent one
        # complete JSON completion, which is still the model's answer.
        if not saw_event:
            body = "\n".join(plain_lines).strip()
            try:
                data = json.loads(body) if body else None
            except json.JSONDecodeError:
                data = None
            if not isinstance(data, dict):
                raise ProviderInvalidResponseError("empty_stream")
            usage = data.get("usage")
            self._validate_model_identity(data)
            content = _chat_result(data).content
            if metadata is not None:
                metadata["_response_seen"] = True
                metadata.update({k: data[k] for k in ("id", "model", "usage") if k in data})
                metadata["finish_reason"] = data["choices"][0].get("finish_reason")
            report_stream_state(kind="json", completed=True)
            if content:
                yield content
        token_in, token_out, cache_read, cache_write = usage_counts(usage)
        if token_in or token_out:
            report_stream_usage(
                token_in=token_in,
                token_out=token_out,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
            )


def dashscope_rerank_endpoint(base_url: str, model: str) -> str | None:
    """These DashScope models use the native nested request/response contract.

    Official hosts, and gateways that expose DashScope's own layout (the base
    URL ends in ``/compatible-mode/v1``, as :func:`is_dashscope_compatible_url`
    detects for embeddings), serve it on the same host. Such a gateway has no
    OpenAI-style ``/rerank`` route (batch 4 probe: 404).
    """
    from urllib.parse import urlsplit

    parsed = urlsplit(base_url)
    host = parsed.hostname or ""
    official = host == "dashscope.aliyuncs.com" or host.endswith(".maas.aliyuncs.com")
    if (
        parsed.scheme == "https"
        and (official or is_dashscope_compatible_url(base_url))
        and model in {"qwen3.7-text-rerank", "qwen3-vl-rerank", "gte-rerank-v2"}
    ):
        return f"{parsed.scheme}://{parsed.netloc}/api/v1/services/rerank/text-rerank/text-rerank"
    return None


def billed_input_tokens(data: object) -> int | None:
    """Input tokens an embedding or rerank response reports, if it reports any.

    DashScope's native rerank bills ``usage.total_tokens`` (the query counted
    once per document); OpenAI-style embeddings report ``prompt_tokens`` and an
    equal ``total_tokens``; some relays use ``input_tokens``.
    """

    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return None
    for key in ("total_tokens", "input_tokens", "prompt_tokens"):
        value = usage.get(key)
        if type(value) is int and value >= 0:
            return value
    return None


class OpenAICompatibleRerank:
    """Hosted /rerank APIs, plus the documented native DashScope text dialect.

    兼容 bge-reranker / Qwen3-reranker 等托管模型。响应通常按分数降序返回
    `results: [{index, relevance_score}]`,需按 index 还原回 docs 原序。
    """

    def __init__(self, base_url: str, api_key: str, model: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model

    async def rerank(self, query: str, docs: list[str]) -> list[float]:
        if not docs:
            return []
        native_endpoint = dashscope_rerank_endpoint(self.base_url, self.model)
        payload = (
            {"model": self.model, "input": {"query": query, "documents": docs},
             "parameters": {"top_n": len(docs), "return_documents": False}}
            if native_endpoint else {"model": self.model, "query": query, "documents": docs}
        )
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                native_endpoint or f"{self.base_url}/rerank", headers=headers, json=payload
            )
            resp.raise_for_status()
            data = _json_body(resp)

        scores = [0.0] * len(docs)
        results = (data.get("output", {}).get("results", []) if native_endpoint
                   else data.get("results", data.get("data", [])))
        seen = set()
        for item in results:
            index = item.get("index")
            if not isinstance(index, int) or not (0 <= index < len(docs)):
                if native_endpoint:
                    raise ValueError("invalid_rerank_response")
                continue
            score = item.get("relevance_score", item.get("score", 0.0))
            if native_endpoint:
                import math

                if type(index) is not int or index in seen or not math.isfinite(float(score)):
                    raise ValueError("invalid_rerank_response")
                seen.add(index)
            scores[index] = float(score)
        if native_endpoint and len(seen) != len(docs):
            raise ValueError("incomplete_rerank_response")
        billed = billed_input_tokens(data)
        if billed is not None:
            report_call_usage(token_in=billed)
        return scores


def is_volcengine_coding_embedding_url(base_url: str) -> bool:
    """Return whether this is the dimension-aware Coding Plan endpoint."""
    from urllib.parse import urlsplit

    parsed = urlsplit(base_url.strip())
    return (
        parsed.scheme == "https"
        and parsed.hostname == "ark.cn-beijing.volces.com"
        and parsed.path.rstrip("/") == "/api/coding/v3"
    )


def is_dashscope_compatible_url(base_url: str) -> bool:
    """Return whether this is an Alibaba Model Studio (DashScope) compatible-mode endpoint."""
    from urllib.parse import urlsplit

    path = urlsplit(base_url.strip()).path.rstrip("/")
    return path == "/compatible-mode/v1" or path.startswith("/compatible-mode/v1/")


# DashScope rejects larger embedding batches with a 400 (documented limit 10 for
# its text-embedding models); other OpenAI-compatible endpoints take the caller's batch.
_DASHSCOPE_EMBEDDING_BATCH = 10


def embedding_batch_limit(base_url: str) -> int | None:
    if is_volcengine_coding_embedding_url(base_url):
        return 8
    if is_dashscope_compatible_url(base_url):
        return _DASHSCOPE_EMBEDDING_BATCH
    return None


def openai_embedding_payload(
    texts: list[str], *, model: str, dimensions: int | None = None
) -> dict[str, object]:
    payload: dict[str, object] = {"model": model, "input": texts}
    if dimensions is not None:
        payload["dimensions"] = max(1, int(dimensions))
    return payload


class OpenAICompatibleEmbedding:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        *,
        dimensions: int | None = None,
        max_batch: int | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.dimensions = dimensions
        self.max_batch = max_batch if max_batch is None else max(1, int(max_batch))

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self.max_batch is not None and len(texts) > self.max_batch:
            vectors: list[list[float]] = []
            for start in range(0, len(texts), self.max_batch):
                vectors.extend(await self._embed_once(texts[start : start + self.max_batch]))
            return vectors
        return await self._embed_once(texts)

    async def _embed_once(self, texts: list[str]) -> list[list[float]]:
        payload = openai_embedding_payload(
            texts, model=self.model, dimensions=self.dimensions
        )
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                f"{self.base_url}/embeddings", headers=headers, json=payload
            )
            resp.raise_for_status()
            data = _json_body(resp)
        rows = data.get("data")
        if not isinstance(rows, list) or not all(
            isinstance(item, dict) and isinstance(item.get("embedding"), list) for item in rows
        ):
            raise ProviderInvalidResponseError("error_body" if "error" in data else "missing_embeddings")
        if len(rows) != len(texts):
            raise ProviderInvalidResponseError("missing_embeddings")
        vectors = [item["embedding"] for item in rows]
        if self.dimensions is not None and any(
            len(vector) != self.dimensions for vector in vectors
        ):
            raise ValueError("embedding_dimension_mismatch")
        billed = billed_input_tokens(data)
        if billed is not None:
            report_call_usage(token_in=billed)
        return vectors


# vision/OCR 默认提示词:vision 产可检索描述,OCR 逐字抽取。
_VISION_PROMPT = "请用简洁中文描述这张图片/图表的关键信息(对象、数据、结论),便于知识库检索。"
_OCR_PROMPT = "请逐字提取图片中的全部文字,保持原有顺序与换行,只输出文字本身,不要额外说明。"


class _VisionChat:
    """基于 OpenAI 兼容 ``chat/completions`` 多模态(image_url)的视觉调用基类。

    复用主 LLM 的 base_url/api_key(多模态通常与生成共用同一网关),按需指定模型。
    """

    def __init__(
        self, base_url: str, api_key: str, model: str, max_output_tokens: int = 2048
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.max_output_tokens = max(1, int(max_output_tokens))

    async def _describe(self, image_bytes: bytes, filename: str, prompt: str) -> LLMResult:
        data_url = f"data:{_image_mime(filename)};base64,{base64.b64encode(image_bytes).decode()}"
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
            "stream": False,
            "max_tokens": self.max_output_tokens,
        }
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                f"{self.base_url}/chat/completions", headers=headers, json=payload
            )
            resp.raise_for_status()
            data = _json_body(resp)
        return _chat_result(data, empty_content="")


class OpenAICompatibleVision(_VisionChat):
    async def describe_image(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        return await self._describe(image_bytes, filename, _VISION_PROMPT)


class OpenAICompatibleOcr(_VisionChat):
    async def extract_text(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        return await self._describe(image_bytes, filename, _OCR_PROMPT)
