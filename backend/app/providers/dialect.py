"""Provider dialect registry: capabilities, runtime mapping and probe protocol."""

from dataclasses import dataclass
from typing import Any, Literal

from app.providers.ark import (
    ark_multimodal_embedding_payload,
    parse_ark_multimodal_embedding,
)
from app.providers.openai_compatible import (
    is_dashscope_compatible_url,
    is_volcengine_coding_embedding_url,
    openai_embedding_payload,
)

ProviderKind = Literal[
    "openai_compatible", "ark_multimodal", "ollama", "cohere", "local_bge", "dev"
]
ProviderCapability = Literal["llm", "embedding", "rerank", "vision", "ocr"]
ProviderStatus = Literal[
    "untested", "ready", "auth_failed", "unreachable", "incompatible", "timeout"
]


class ProviderProbeError(ValueError):
    pass


@dataclass(frozen=True)
class ProviderProbeRequest:
    method: Literal["GET", "POST"]
    suffix: str
    payload: dict[str, Any] | None = None
    # A full URL on the base URL's own scheme and host, for dialects whose
    # endpoint is not below the base path (DashScope native rerank).
    url: str | None = None


@dataclass(frozen=True)
class ProviderProbeOutcome:
    status: ProviderStatus
    message: str
    models: list[str]


@dataclass(frozen=True)
class ProviderDialect:
    kind: ProviderKind
    capabilities: frozenset[ProviderCapability]
    runtime_names: dict[ProviderCapability, str]
    metadata_suffix: str = "/models"

    def runtime_provider(self, capability: str) -> str:
        if capability not in self.capabilities:
            raise ValueError("provider_capability_unavailable")
        return self.runtime_names[capability]


def _same_runtime(name: str, *capabilities: ProviderCapability) -> dict[ProviderCapability, str]:
    return {capability: name for capability in capabilities}


PROVIDER_DIALECTS: dict[ProviderKind, ProviderDialect] = {
    "openai_compatible": ProviderDialect(
        kind="openai_compatible",
        capabilities=frozenset({"llm", "embedding", "rerank", "vision", "ocr"}),
        runtime_names={
            "llm": "openai",
            "embedding": "openai",
            "rerank": "api",
            "vision": "openai",
            "ocr": "openai",
        },
    ),
    "ark_multimodal": ProviderDialect(
        kind="ark_multimodal",
        capabilities=frozenset({"embedding"}),
        runtime_names=_same_runtime("ark_multimodal", "embedding"),
    ),
    "ollama": ProviderDialect(
        kind="ollama",
        capabilities=frozenset({"llm", "embedding"}),
        runtime_names=_same_runtime("ollama", "llm", "embedding"),
        metadata_suffix="/api/tags",
    ),
    "cohere": ProviderDialect(
        kind="cohere",
        capabilities=frozenset({"rerank"}),
        runtime_names=_same_runtime("cohere", "rerank"),
    ),
    "local_bge": ProviderDialect(
        kind="local_bge",
        capabilities=frozenset({"embedding", "rerank"}),
        runtime_names=_same_runtime("local_bge", "embedding", "rerank"),
    ),
    "dev": ProviderDialect(
        kind="dev",
        capabilities=frozenset({"llm", "embedding", "rerank", "vision", "ocr"}),
        runtime_names=_same_runtime("dev", "llm", "embedding", "rerank", "vision", "ocr"),
    ),
}


def get_provider_dialect(kind: str) -> ProviderDialect:
    try:
        return PROVIDER_DIALECTS[kind]  # type: ignore[index]
    except KeyError as exc:
        raise ValueError("provider_kind_unsupported") from exc


def validate_provider_capabilities(kind: str, capabilities: list[str]) -> None:
    if not set(capabilities).issubset(get_provider_dialect(kind).capabilities):
        raise ValueError("provider_capability_unavailable")


def runtime_provider_for_kind(kind: str, capability: str) -> str:
    return get_provider_dialect(kind).runtime_provider(capability)


def connection_kind_for_runtime(provider: str, capability: str) -> ProviderKind:
    if provider in {"dev", "ollama", "local_bge"}:
        return provider  # type: ignore[return-value]
    if provider == "ark_multimodal" and capability == "embedding":
        return "ark_multimodal"
    if provider == "cohere" and capability == "rerank":
        return "cohere"
    return "openai_compatible"


def build_provider_probe(
    *,
    kind: str,
    mode: str,
    base_url: str,
    capability: str | None,
    model: str | None,
    embedding_dim: int | None,
) -> ProviderProbeRequest:
    dialect = get_provider_dialect(kind)
    if mode != "live":
        return ProviderProbeRequest(method="GET", suffix=dialect.metadata_suffix)
    if not capability or not model:
        raise ProviderProbeError("provider_live_test_required")
    dialect.runtime_provider(capability)
    if capability == "llm":
        if kind == "ollama":
            return ProviderProbeRequest(
                method="POST",
                suffix="/api/chat",
                payload={
                    "model": model,
                    "messages": [{"role": "user", "content": "ping"}],
                    "stream": False,
                    "options": {"num_predict": 1},
                },
            )
        return ProviderProbeRequest(
            method="POST",
            suffix="/chat/completions",
            payload={
                "model": model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
                "stream": False,
            },
        )
    if capability == "embedding":
        if kind == "ark_multimodal":
            if not embedding_dim:
                raise ProviderProbeError("provider_embedding_dim_required")
            suffix = "" if base_url.rstrip("/").endswith("/embeddings/multimodal") else "/embeddings/multimodal"
            payload = ark_multimodal_embedding_payload(
                "ping", model=model, dimensions=embedding_dim
            )
        elif kind == "ollama":
            suffix = "/api/embeddings"
            payload = {"model": model, "prompt": "ping"}
        else:
            suffix = "/embeddings"
            payload = openai_embedding_payload(
                ["ping"],
                model=model,
                dimensions=(
                    embedding_dim
                    if is_volcengine_coding_embedding_url(base_url)
                    or is_dashscope_compatible_url(base_url)
                    else None
                ),
            )
        return ProviderProbeRequest(method="POST", suffix=suffix, payload=payload)
    if capability == "rerank":
        from app.providers.openai_compatible import dashscope_rerank_endpoint

        native = dashscope_rerank_endpoint(base_url, model)
        if native:
            return ProviderProbeRequest(
                method="POST",
                suffix="",
                url=native,
                payload={"model": model, "input": {"query": "ping", "documents": ["ping", "pong"]},
                         "parameters": {"return_documents": False}},
            )
        return ProviderProbeRequest(
            method="POST",
            suffix="/rerank",
            payload={"model": model, "query": "ping", "documents": ["ping", "pong"]},
        )
    raise ProviderProbeError("provider_live_test_required")


def parse_provider_probe(
    *,
    kind: str,
    mode: str,
    capability: str | None,
    model: str | None,
    embedding_dim: int | None,
    data: dict[str, Any],
    existing_models: list[str],
) -> ProviderProbeOutcome:
    if mode != "live":
        raw = data.get("models", []) if kind == "ollama" else data.get("data", [])
        models = sorted(
            {
                str(item.get("name") or item.get("model") or item.get("id"))
                for item in raw
                if isinstance(item, dict)
                and (item.get("name") or item.get("model") or item.get("id"))
            }
        )
        return ProviderProbeOutcome(
            status="ready",
            message="连接可用。" if models else "连接可用，请手动填写模型名。",
            models=models,
        )

    if capability == "llm":
        if kind == "ollama":
            message = data.get("message")
            if not isinstance(message, dict) or not isinstance(message.get("content"), str):
                raise ProviderProbeError("provider_response_invalid")
        else:
            choices = data.get("choices")
            if not isinstance(choices, list) or not choices:
                raise ProviderProbeError("provider_response_invalid")
    elif capability == "embedding":
        if kind == "ark_multimodal":
            vector = parse_ark_multimodal_embedding(data)
        elif kind == "ollama":
            vector = data.get("embedding")
            if not isinstance(vector, list) or not vector:
                raise ProviderProbeError("provider_response_invalid")
        else:
            rows = data.get("data")
            if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
                raise ProviderProbeError("provider_response_invalid")
            vector = rows[0].get("embedding")
            if not isinstance(vector, list) or not vector:
                raise ProviderProbeError("provider_response_invalid")
        if embedding_dim and len(vector) != embedding_dim:
            return ProviderProbeOutcome(
                status="incompatible",
                message="Embedding 维度与配置不一致。",
                models=[],
            )
    elif capability == "rerank":
        output = data.get("output")
        rows = data.get("results", data.get("data"))
        if rows is None and isinstance(output, dict):
            rows = output.get("results")
        if not isinstance(rows, list) or not rows:
            raise ProviderProbeError("provider_response_invalid")
    else:
        raise ProviderProbeError("provider_response_invalid")

    models = sorted(set(existing_models) | ({model} if model else set()))
    return ProviderProbeOutcome(
        status="ready",
        message="指定模型真实验证通过。",
        models=models,
    )
