"""按配置实例化 Provider。新增 provider 在此注册即可。"""
import functools
import hashlib
import re
from typing import Any

from app.config import settings
from app.observability.budget import (
    BudgetedLLM,
    BudgetedEmbedding,
    BudgetedOcr,
    BudgetedReranker,
    BudgetedVision,
    budget_enabled,
    output_token_cap,
    resolve_runtime_pricing,
)
from app.observability.execution_meter import (
    MeteredEmbedding,
    MeteredLLM,
    MeteredReranker,
    InvocationPricing,
    current_execution_meter,
)
from app.providers.base import EmbeddingProvider, LLMProvider, OcrProvider, RerankProvider, VisionProvider
from app.providers.ark import ArkMultimodalEmbedding
from app.providers.dev import DevEmbedding, DevLLM, DevOcr, DevRerank, DevVision
from app.providers.ollama import OllamaEmbedding, OllamaLLM
from app.providers.openai_compatible import (
    OpenAICompatibleEmbedding,
    OpenAICompatibleLLM,
    OpenAICompatibleOcr,
    OpenAICompatibleRerank,
    OpenAICompatibleVision,
    embedding_batch_limit,
    is_dashscope_compatible_url,
    is_volcengine_coding_embedding_url,
)
from app.providers.resilience import (
    FailoverLLM,
    FailoverReranker,
    ResilientEmbedding,
    ResilientLLM,
    ResilientOcr,
    ResilientReranker,
    ResilientVision,
    RetryPolicy,
    metadata_probe_for,
)


def _runtime_value(runtime_settings: dict[str, Any] | None, key: str, fallback: str) -> str:
    if runtime_settings is None:
        return fallback
    value = runtime_settings.get(key)
    if value is None:
        return fallback
    return str(value)


def _runtime_int(runtime_settings: dict[str, Any] | None, key: str, fallback: int) -> int:
    if runtime_settings is None:
        return fallback
    value = runtime_settings.get(key)
    if value is None:
        return fallback
    return max(1, int(value))


def _resilience_enabled(runtime_settings: dict[str, Any] | None) -> bool:
    # Development providers are intentionally deterministic and local. Production defaults on.
    if runtime_settings and "provider_resilience_enabled" in runtime_settings:
        return bool(runtime_settings["provider_resilience_enabled"])
    return not settings.debug


def _route_label(runtime, provider, model, capability):
    from hashlib import sha256
    rid = _route_id(runtime, provider, model, capability)
    return f"{provider}:{model}@{sha256(rid.encode()).hexdigest()[:16]}"


def _route_id(runtime_settings: dict[str, Any] | None, provider: str, model: str, capability: str) -> str:
    # 熔断/健康路由键必须按能力隔离:embedding 的连续失败不得打开 chat 的熔断
    # (反之亦然),因此只取该能力自己的连接 ID,且始终带能力后缀。
    # provider_connection_id 是仅指 LLM 连接的旧键,不得用于其他能力。
    connection_id = ""
    if runtime_settings:
        connection_id = str(runtime_settings.get(f"{capability}_connection_id") or "")
        if not connection_id and capability == "llm":
            connection_id = str(runtime_settings.get("provider_connection_id") or "")
    if connection_id:
        return f"{connection_id}:{model.strip()}:{capability}"
    return f"{provider}:{model}:{capability}"


STRUCTURED_LLM_PURPOSES = frozenset({
    "router", "query_rewrite", "verifier", "eval_metric", "memory_extract", "memory_match",
})


_DEEPSEEK_V4_RE = re.compile(r"deepseek-v4(?:\.\d+)?-(?:flash|pro)(?:-.+)?")
_GLM_5_RE = re.compile(r"glm-5(?:\.\d+)?(?:-.+)?")


def structured_thinking_type(model: str, purpose: str) -> str | None:
    # DeepSeek V4 / V4.1 defaults to thinking, and so does GLM-5 on gateways that
    # expose its reasoning (spending hundreds of reasoning tokens on a single
    # claim verification). Reasoning shares the completion budget, so the
    # 256/512-token structured helpers may never reach the JSON. Both accept
    # the same ``thinking`` switch. Keep ordinary generation and other model
    # dialects at provider defaults.
    name = model.casefold()
    is_deepseek_v4 = _DEEPSEEK_V4_RE.fullmatch(name) is not None
    thinks_by_default = is_deepseek_v4 or _GLM_5_RE.fullmatch(name) is not None
    return "disabled" if thinks_by_default and purpose in STRUCTURED_LLM_PURPOSES else None


def _raw_llm(provider: str, model: str, base_url: str, api_key: str, cap: int,
             purpose: str = "generation", enforce_model_identity: bool = False,
             enforce_exact_model_identity: bool = False, reasoning_effort: str | None = None,
             timeout_seconds: float = 120, stream_generate: bool = False) -> LLMProvider:
    if provider == "dev":
        return DevLLM(model=model)
    if provider == "ollama":
        return OllamaLLM(base_url=base_url, model=model, max_output_tokens=cap)
    return OpenAICompatibleLLM(
        base_url=base_url,
        api_key=api_key,
        model=model,
        max_output_tokens=cap,
        thinking_type=structured_thinking_type(model, purpose),
        enforce_model_identity=enforce_model_identity,
        enforce_exact_model_identity=enforce_exact_model_identity,
        reasoning_effort=reasoning_effort,
        timeout_seconds=timeout_seconds,
        stream_generate=stream_generate,
    )


def _resilient_llm(
    runtime_settings: dict[str, Any] | None,
    *,
    provider: str,
    model: str,
    base_url: str,
    api_key: str,
    cap: int,
    purpose: str,
    route_capability: str = "llm",
) -> LLMProvider:
    effort = ((runtime_settings or {}).get("evaluation_structured_reasoning_effort")
              if purpose in STRUCTURED_LLM_PURPOSES and model.casefold().rsplit("/", 1)[-1].startswith("grok-")
              else None)
    llm = _raw_llm(provider, model, base_url, api_key, cap, purpose,
                   bool((runtime_settings or {}).get("evaluation_enforce_model_identity")),
                   bool((runtime_settings or {}).get("evaluation_enforce_exact_model_identity")),
                   **({"reasoning_effort": effort} if effort else {}),
                   **({"timeout_seconds": runtime_settings["evaluation_provider_timeout_seconds"]}
                      if runtime_settings and "evaluation_provider_timeout_seconds" in runtime_settings else {}),
                   **({"stream_generate": True} if (runtime_settings or {}).get("evaluation_stream_generate") else {}))
    route_id = _route_id(runtime_settings, provider, model, route_capability)
    # Meter the raw route before resilience and budgeting.  This means every
    # retry/fallback attempt gets its own record and its own route pricing.
    if current_execution_meter() is not None:
        llm = MeteredLLM(
            llm,
            purpose=purpose,
            pricing=_meter_pricing(runtime_settings, provider, model, purpose),
            max_output_tokens=cap,
            provider=provider,
            model=model,
            route_id=route_id,
        )
    if (
        runtime_settings is not None
        and budget_enabled(runtime_settings)
        and provider not in {"dev", "ollama"}
    ):
        llm = BudgetedLLM(
            llm,
            runtime_settings=runtime_settings,
            provider=provider,
            model=model,
            purpose=purpose,
            max_output_tokens=cap,
        )
    # Every retry must reserve and settle separately, including failed attempts.
    if _resilience_enabled(runtime_settings) and provider != "dev":
        llm = ResilientLLM(
            llm, provider=provider, model=model, purpose=purpose, route_id=route_id,
            policy=RetryPolicy.from_runtime(runtime_settings),
            metadata_probe=metadata_probe_for(provider, base_url, api_key),
        )
    return llm


def _meter_pricing(
    runtime_settings: dict[str, Any] | None,
    provider: str,
    model: str,
    purpose: str,
) -> InvocationPricing | None:
    if runtime_settings is None:
        return None
    try:
        values = resolve_runtime_pricing(runtime_settings, provider, model, purpose)
    except Exception:  # Pricing validation belongs to settings/budget, not observation.
        return None
    return InvocationPricing(
        input_price=values["input_price"],
        output_price=values["output_price"],
        request_price=values["request_price"],
        billing_mode=values["billing_mode"],
        cost_basis=values["cost_basis"],
        cache_read_price=values.get("cache_read_price"),
        cache_write_price=values.get("cache_write_price"),
    )


def _resolve_llm_route(
    runtime_settings: dict[str, Any] | None,
    *,
    purpose: str,
) -> tuple[str, str, str, str, str, bool]:
    """Resolve provider/model/base_url/api_key/route_capability and whether primary fallback applies.

    When ``purpose == "router"`` and any ``router_*`` setting is configured,
    route intent classification independently so operators can bind a fast
    local model (e.g. Ollama) without leaking the primary LLM API key or
    tripping the primary LLM circuit breaker.
    """
    primary_provider = _runtime_value(runtime_settings, "llm_provider", settings.llm_provider)
    primary_model = _runtime_value(runtime_settings, "llm_model", settings.llm_model)
    primary_base_url = _runtime_value(runtime_settings, "llm_base_url", settings.llm_base_url)
    primary_api_key = _runtime_value(runtime_settings, "llm_api_key", settings.llm_api_key)
    if purpose != "router":
        return primary_provider, primary_model, primary_base_url, primary_api_key, "llm", True

    router_provider = _runtime_value(runtime_settings, "router_provider", settings.router_provider).strip()
    router_base_url = _runtime_value(runtime_settings, "router_base_url", settings.router_base_url).strip()
    router_model = _runtime_value(runtime_settings, "router_model", settings.router_model).strip()
    router_api_key = _runtime_value(runtime_settings, "router_api_key", settings.router_api_key)
    if not (router_provider or router_base_url or router_model):
        return primary_provider, primary_model, primary_base_url, primary_api_key, "llm", True

    independent_endpoint = bool(router_provider or router_base_url)
    provider = router_provider or primary_provider
    model = router_model or primary_model
    if independent_endpoint:
        default_url = "http://localhost:11434" if provider == "ollama" else settings.llm_base_url
        base_url = router_base_url or default_url
        # Never forward the primary LLM API key to an independent router endpoint.
        return provider, model, base_url, router_api_key, "router", False
    # Same-connection model override: keep primary endpoint/credentials, isolate route health.
    return provider, model, primary_base_url, router_api_key or primary_api_key, "router", True


def get_llm(
    runtime_settings: dict[str, Any] | None = None,
    *,
    purpose: str = "generation",
    max_output_tokens: int | None = None,
) -> LLMProvider:
    from app.evaluation.runtime import ConfiguredLLM, module_runtime, PURPOSE_MODULE
    runtime_settings = module_runtime(runtime_settings, purpose)
    provider, model, base_url, api_key, route_capability, allow_primary_fallback = (
        _resolve_llm_route(runtime_settings, purpose=purpose)
    )
    if route_capability == "router" and allow_primary_fallback and runtime_settings:
        # A router model override shares the connection, but has its own circuit.
        runtime_settings = {**runtime_settings, "router_connection_id":
                            runtime_settings.get("llm_connection_id") or runtime_settings.get("provider_connection_id")}
    cap_settings = runtime_settings or {"llm_max_output_tokens": settings.llm_max_output_tokens}
    cap = output_token_cap(cap_settings, purpose, max_output_tokens)
    llm = _resilient_llm(
        runtime_settings,
        provider=provider,
        model=model,
        base_url=base_url,
        api_key=api_key,
        cap=cap,
        purpose=purpose,
        route_capability=route_capability,
    )
    fallback_entries: list[dict[str, Any]] = []
    if allow_primary_fallback and runtime_settings:
        raw_fallbacks = runtime_settings.get("llm_fallbacks")
        if isinstance(raw_fallbacks, list) and raw_fallbacks:
            fallback_entries = [item for item in raw_fallbacks if isinstance(item, dict)]
        else:
            single_fallback = runtime_settings.get("llm_fallback")
            if isinstance(single_fallback, dict):
                fallback_entries = [single_fallback]
    built_fallbacks: list[tuple[LLMProvider, str]] = []
    for fallback in fallback_entries:
        if not (fallback.get("llm_model") and fallback.get("llm_provider")):
            continue
        fallback_runtime = {**(runtime_settings or {}), **fallback, "provider_resilience_enabled": True}
        # Avoid carrying parent's primary connection id into a legacy/env fallback route.
        if "llm_connection_id" not in fallback:
            fallback_runtime.pop("llm_connection_id", None)
            fallback_runtime.pop("provider_connection_id", None)
        fallback_cap = output_token_cap(fallback_runtime, purpose, max_output_tokens)
        fallback_provider = str(fallback_runtime["llm_provider"])
        fallback_model = str(fallback_runtime["llm_model"])
        fallback_llm = _resilient_llm(
            fallback_runtime,
            provider=fallback_provider,
            model=fallback_model,
            base_url=str(fallback_runtime.get("llm_base_url") or settings.llm_base_url),
            api_key=str(fallback_runtime.get("llm_api_key") or ""),
            cap=fallback_cap,
            purpose=purpose,
        )
        built_fallbacks.append((fallback_llm, _route_label(fallback_runtime, fallback_provider, fallback_model, "llm")))
    if built_fallbacks:
        llm = FailoverLLM(
            llm,
            fallbacks=built_fallbacks,
            primary_label=_route_label(runtime_settings, provider, model, route_capability),
        )
    if (runtime_settings or {}).get("_evaluation_modules") and purpose in PURPOSE_MODULE:
        llm = ConfiguredLLM(llm, prompt=runtime_settings.get("_evaluation_prompt"),
                            temperature=runtime_settings.get("temperature"),
                            max_prompt_tokens=runtime_settings.get("max_prompt_tokens"),
                            module=PURPOSE_MODULE[purpose])
    return llm


def _api_key_fingerprint(api_key: str) -> str:
    """Stable, non-reversible fingerprint of an api_key for cache keying."""
    if not api_key:
        return ""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


@functools.lru_cache(maxsize=32)
def _build_embedding_provider(
    provider: str,
    model: str,
    base_url: str,
    api_key_fingerprint: str,
    api_key: str,
    embedding_dim: int,
) -> EmbeddingProvider:
    """Build (and cache) the underlying EmbeddingProvider.

    finding-11: OpenAICompatibleEmbedding / ArkMultimodalEmbedding /
    OllamaEmbedding each construct an httpx.AsyncClient with its own TLS
    connection pool. Creating them per request prevents keep-alive reuse and
    adds handshake latency on every call. The cache key uses a fingerprint
    of the api_key (never the key itself) so rotation produces a new cache
    entry without persisting secrets in the cache index.

    Wrappers (Metered/Resilient/Budgeted) are NOT cached because they depend
    on per-request runtime_settings (budget, meter, route_id).
    """
    if provider == "dev":
        return DevEmbedding(dim=embedding_dim)
    if provider == "ark_multimodal":
        return ArkMultimodalEmbedding(
            base_url=base_url,
            api_key=api_key,
            model=model,
            dimensions=embedding_dim,
        )
    if provider == "ollama":
        return OllamaEmbedding(base_url=base_url, model=model)
    # local_bge 留待 W2/W5 接入 sentence-transformers;暂走 OpenAI 兼容
    return OpenAICompatibleEmbedding(
        base_url=base_url,
        api_key=api_key,
        model=model,
        dimensions=(
            embedding_dim
            if is_volcengine_coding_embedding_url(base_url)
            or is_dashscope_compatible_url(base_url)
            else None
        ),
        max_batch=embedding_batch_limit(base_url),
    )


def get_embedder(runtime_settings: dict[str, Any] | None = None) -> EmbeddingProvider:
    provider = _runtime_value(runtime_settings, "embedding_provider", settings.embedding_provider)
    model = _runtime_value(runtime_settings, "embedding_model", settings.embedding_model)
    base_url = _runtime_value(
        runtime_settings, "embedding_base_url", settings.embedding_base_url
    )
    api_key = _runtime_value(runtime_settings, "embedding_api_key", settings.embedding_api_key)
    embedding_dim = _runtime_int(runtime_settings, "embedding_dim", settings.embedding_dim)
    embedder: EmbeddingProvider = _build_embedding_provider(
        provider=provider,
        model=model,
        base_url=base_url,
        api_key_fingerprint=_api_key_fingerprint(api_key),
        api_key=api_key,
        embedding_dim=embedding_dim,
    )
    route_id = _route_id(runtime_settings, provider, model, "embedding")
    if current_execution_meter() is not None:
        embedder = MeteredEmbedding(
            embedder,
            pricing=_meter_pricing(runtime_settings, provider, model, "embedding"),
            provider=provider,
            model=model,
            route_id=route_id,
        )
    if runtime_settings is not None and budget_enabled(runtime_settings) and provider not in {"dev", "ollama"}:
        embedder = BudgetedEmbedding(
            embedder, runtime_settings=runtime_settings, provider=provider, model=model
        )
    if _resilience_enabled(runtime_settings) and provider != "dev":
        embedder = ResilientEmbedding(
            embedder,
            provider=provider,
            model=model,
            purpose="embedding",
            route_id=route_id,
            policy=RetryPolicy.from_runtime(runtime_settings),
            metadata_probe=metadata_probe_for(provider, base_url, api_key),
        )
    return embedder


def _single_reranker(
    runtime_settings: dict[str, Any] | None,
    *,
    provider: str,
    model: str,
    base_url: str,
    api_key: str,
) -> RerankProvider:
    if provider == "dev":
        embedding_dim = _runtime_int(runtime_settings, "embedding_dim", settings.embedding_dim)
        return DevRerank(dim=embedding_dim)
    # api / cohere / openai / local_bge(托管):统一走 OpenAI 兼容 /rerank 端点。
    reranker: RerankProvider = OpenAICompatibleRerank(base_url=base_url, api_key=api_key, model=model)
    route_id = _route_id(runtime_settings, provider, model, "rerank")
    if current_execution_meter() is not None:
        reranker = MeteredReranker(
            reranker,
            pricing=_meter_pricing(runtime_settings, provider, model, "rerank"),
            provider=provider,
            model=model,
            route_id=route_id,
        )
    if runtime_settings is not None and budget_enabled(runtime_settings):
        reranker = BudgetedReranker(
            reranker, runtime_settings=runtime_settings, provider=provider, model=model
        )
    if _resilience_enabled(runtime_settings):
        reranker = ResilientReranker(
            reranker,
            provider=provider,
            model=model,
            purpose="rerank",
            route_id=route_id,
            policy=RetryPolicy.from_runtime(runtime_settings),
            metadata_probe=metadata_probe_for(provider, base_url, api_key),
        )
    return reranker


def get_reranker(runtime_settings: dict[str, Any] | None = None) -> RerankProvider | None:
    provider = _runtime_value(runtime_settings, "rerank_provider", settings.rerank_provider)
    if provider == "none":
        return None
    base_url = _runtime_value(runtime_settings, "rerank_base_url", settings.rerank_base_url)
    api_key = _runtime_value(runtime_settings, "rerank_api_key", settings.rerank_api_key)
    model = _runtime_value(runtime_settings, "rerank_model", settings.rerank_model)
    reranker = _single_reranker(
        runtime_settings,
        provider=provider,
        model=model,
        base_url=base_url,
        api_key=api_key,
    )
    raw_fallbacks = (runtime_settings or {}).get("rerank_fallbacks")
    built_fallbacks: list[tuple[RerankProvider, str]] = []
    if isinstance(raw_fallbacks, list):
        for fallback in raw_fallbacks:
            if not isinstance(fallback, dict):
                continue
            fb_provider = str(fallback.get("rerank_provider") or "").strip()
            fb_model = str(fallback.get("rerank_model") or "").strip()
            if not fb_provider or fb_provider == "none" or not fb_model:
                continue
            fallback_runtime = {**(runtime_settings or {}), **fallback, "provider_resilience_enabled": True}
            if "rerank_connection_id" not in fallback:
                fallback_runtime.pop("rerank_connection_id", None)
            fb_reranker = _single_reranker(
                fallback_runtime,
                provider=fb_provider,
                model=fb_model,
                base_url=str(fallback_runtime.get("rerank_base_url") or settings.rerank_base_url),
                api_key=str(fallback_runtime.get("rerank_api_key") or ""),
            )
            built_fallbacks.append((fb_reranker, _route_label(fallback_runtime, fb_provider, fb_model, "rerank")))
    if built_fallbacks:
        reranker = FailoverReranker(
            reranker,
            built_fallbacks,
            primary_label=_route_label(runtime_settings, provider, model, "rerank"),
        )
    return reranker


def get_ocr_provider(
    runtime_settings: dict[str, Any] | None = None, *, purpose: str = "ocr"
) -> OcrProvider:
    provider = _runtime_value(runtime_settings, "ocr_provider", settings.ocr_provider)
    cap_settings = runtime_settings or {"llm_max_output_tokens": settings.llm_max_output_tokens}
    cap = output_token_cap(cap_settings, purpose)
    if provider == "dev":
        ocr: OcrProvider = DevOcr()
    if provider in {"openai", "api"}:
        # 多模态 OCR 复用主 LLM 的网关/密钥(同一兼容端点)。
        base_url = _runtime_value(
            runtime_settings,
            "ocr_base_url",
            _runtime_value(runtime_settings, "llm_base_url", settings.llm_base_url),
        )
        api_key = _runtime_value(
            runtime_settings,
            "ocr_api_key",
            _runtime_value(runtime_settings, "llm_api_key", settings.llm_api_key),
        )
        model = _runtime_value(runtime_settings, "llm_model", settings.llm_model)
        ocr = OpenAICompatibleOcr(
            base_url=base_url,
            api_key=api_key,
            model=model,
            max_output_tokens=cap,
        )
    elif provider != "dev":
        raise ValueError(f"Unsupported OCR provider: {provider}")
    if (
        runtime_settings is not None
        and budget_enabled(runtime_settings)
        and provider not in {"dev"}
    ):
        ocr = BudgetedOcr(
            ocr,
            runtime_settings=runtime_settings,
            provider=provider,
            model=_runtime_value(runtime_settings, "llm_model", settings.llm_model),
            purpose=purpose,
        )
    if _resilience_enabled(runtime_settings) and provider != "dev":
        ocr = ResilientOcr(
            ocr, provider=provider,
            model=_runtime_value(runtime_settings, "llm_model", settings.llm_model),
            purpose=purpose,
            route_id=_route_id(runtime_settings, provider, _runtime_value(runtime_settings, "llm_model", settings.llm_model), "ocr"),
            policy=RetryPolicy.from_runtime(runtime_settings),
            metadata_probe=metadata_probe_for(provider, base_url, api_key),
        )
    return ocr


def get_vision_provider(
    runtime_settings: dict[str, Any] | None = None, *, purpose: str = "vision"
) -> VisionProvider:
    provider = _runtime_value(runtime_settings, "vision_provider", settings.vision_provider)
    cap_settings = runtime_settings or {"llm_max_output_tokens": settings.llm_max_output_tokens}
    cap = output_token_cap(cap_settings, purpose)
    if provider == "dev":
        vision: VisionProvider = DevVision()
    if provider in {"openai", "api"}:
        base_url = _runtime_value(
            runtime_settings,
            "vision_base_url",
            _runtime_value(runtime_settings, "llm_base_url", settings.llm_base_url),
        )
        api_key = _runtime_value(
            runtime_settings,
            "vision_api_key",
            _runtime_value(runtime_settings, "llm_api_key", settings.llm_api_key),
        )
        model = _runtime_value(runtime_settings, "llm_model", settings.llm_model)
        vision = OpenAICompatibleVision(
            base_url=base_url,
            api_key=api_key,
            model=model,
            max_output_tokens=cap,
        )
    elif provider != "dev":
        raise ValueError(f"Unsupported vision provider: {provider}")
    if (
        runtime_settings is not None
        and budget_enabled(runtime_settings)
        and provider not in {"dev"}
    ):
        vision = BudgetedVision(
            vision,
            runtime_settings=runtime_settings,
            provider=provider,
            model=_runtime_value(runtime_settings, "llm_model", settings.llm_model),
            purpose=purpose,
        )
    if _resilience_enabled(runtime_settings) and provider != "dev":
        vision = ResilientVision(
            vision, provider=provider,
            model=_runtime_value(runtime_settings, "llm_model", settings.llm_model),
            purpose=purpose,
            route_id=_route_id(runtime_settings, provider, _runtime_value(runtime_settings, "llm_model", settings.llm_model), "vision"),
            policy=RetryPolicy.from_runtime(runtime_settings),
            metadata_probe=metadata_probe_for(provider, base_url, api_key),
        )
    return vision
