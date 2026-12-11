"""任务级模块配置；不改工作区设置，不让候选覆盖渗入 Judge。"""
from __future__ import annotations

from contextlib import aclosing
from copy import deepcopy
import math
import uuid

PURPOSE_MODULE = {
    "chat": "generation", "regenerate": "generation", "generation": "generation",
    "verifier": "verification", "agent_planner": "planning",
    "router": "planning", "query_rewrite": "planning",
}
# All entries below are read by the current engine, not arbitrary runtime settings.
PARAMETERS = {
    "retrieval": {"fusion_method": {"rrf", "convex"}, "fusion_vector_alpha": (0., 1.),
                  "vector_top_k": (1, 100), "keyword_top_k": (1, 100), "rrf_k": (1, 100),
                  "keyword_search_mode": {"legacy_ts_rank", "bm25_section"},
                  "keyword_section_weight": (0., 0.8)},
    "rerank": {"rerank_top_k": (1, 30), "rerank_pool_size": (1, 100),
               "rerank_input": {"content", "heading_content"}, "neighbor_expansion_chunks": (0, 10)},
    "generation": {"temperature": (0., 2.), "llm_max_output_tokens": (256, 8192),
                   "max_generation_context_chunks": (1, 30)},
    "verification": {"temperature": (0., 2.), "llm_max_output_tokens": (256, 8192)},
    "planning": {"temperature": (0., 2.), "llm_max_output_tokens": (256, 8192)},
    "memory": {"memory_limit": (0, 30)},
}
LLM_MODULES = ("generation", "verification", "planning")


def validate_parameters(module, parameters):
    allowed = PARAMETERS[module]
    for key, value in parameters.items():
        model_keys = ({"llm_model", "llm_connection_id"} if module in LLM_MODULES else
                      {"rerank_model", "rerank_connection_id"} if module == "rerank" else set())
        if key in model_keys:
            if not isinstance(value, str) or not value.strip() or len(value) > 200:
                raise ValueError("invalid_experiment_model")
            if key.endswith("connection_id"):
                uuid.UUID(value)
            continue
        rule = allowed.get(key)
        if rule is None:
            raise ValueError(f"unsupported_module_parameter:{key}")
        if isinstance(rule, set):
            if not isinstance(value, str) or value not in rule:
                raise ValueError(f"invalid_module_parameter:{key}")
        elif (isinstance(value, bool) or not isinstance(value, (int, float))
              or not math.isfinite(value) or not rule[0] <= value <= rule[1]
              or (isinstance(rule[0], int) and not isinstance(value, int))):
            raise ValueError(f"invalid_module_parameter:{key}")


def module_runtime(runtime, purpose):
    """Resolve after caller-side verifier inheritance; eval_metric never receives an override."""
    if not runtime or not runtime.get("_evaluation_modules"):
        return runtime
    module = PURPOSE_MODULE.get(purpose)
    if module is None:
        return runtime
    return {**runtime, **runtime["_evaluation_modules"].get(module, {}), "llm_fallback": None, "llm_fallbacks": None}


class ConfiguredLLM:
    """Change the actual request before gateway reservation, byte limits and metering."""
    def __init__(self, delegate, *, prompt=None, temperature=None, max_prompt_tokens=None, module=None):
        self.delegate, self.prompt, self.temperature = delegate, prompt, temperature
        self.max_prompt_tokens = max_prompt_tokens
        self.module = module

    def _request(self, messages, options):
        messages = deepcopy(messages)
        if self.prompt is not None:
            # The first system message is the template. Later system messages
            # carry selected presentation preferences and must remain unchanged.
            first = next((i for i, message in enumerate(messages) if message.get("role") == "system"), None)
            if first is None:
                messages.insert(0, {"role": "system", "content": self.prompt})
            else:
                messages[first] = {**messages[first], "content": self.prompt}
        if self.temperature is not None:
            options = {**options, "temperature": self.temperature}
        if self.prompt is not None and self.max_prompt_tokens:
            from app.ingestion.tokenizer import estimate_tokens
            if sum(estimate_tokens(m.get("content", "")) + 6 for m in messages) > self.max_prompt_tokens:
                raise ValueError("experiment_prompt_exceeds_context_budget")
        if self.module:
            from app.evaluation.capture import update_prepared_messages
            update_prepared_messages(self.module, messages)
        return messages, options

    async def generate(self, messages, **options):
        messages, options = self._request(messages, options)
        return await self.delegate.generate(messages, **options)

    async def stream(self, messages, **options):
        messages, options = self._request(messages, options)
        async with aclosing(self.delegate.stream(messages, **options)) as stream:
            async for delta in stream:
                yield delta


async def resolve_variant(db, base, *, module, parameters, prompt=None, strip_fallback: bool = False):
    """Freeze all LLM modules, including inherited verifier; credentials stay runtime-only."""
    from app.rag.verifier import verifier_runtime
    from app.services.provider_connection_service import (
        require_ready_provider_connection, resolve_connection_runtime,
    )
    from app.services.model_price_service import attach_approved_quote

    validate_parameters(module, parameters)
    runtime = deepcopy(base)
    if strip_fallback:
        runtime["llm_fallback"] = None
        runtime["llm_fallbacks"] = None
        runtime["rerank_fallbacks"] = None
    elif runtime.get("llm_fallback") or runtime.get("llm_fallbacks"):
        raise ValueError("experiment_requires_fixed_route")
    route_keys = {k for k in base if k.startswith("llm_") or k in {
        "provider_connection_id", "approved_price_quotes"}}
    modules = {}
    for name in LLM_MODULES:
        resolved = verifier_runtime(base) if name == "verification" else base
        modules[name] = {k: deepcopy(resolved.get(k)) for k in route_keys}
        modules[name]["llm_fallback"] = None
        modules[name]["llm_fallbacks"] = None
    if module in LLM_MODULES:
        target = modules[module]
        connection_id = parameters.get("llm_connection_id", target.get("llm_connection_id"))
        if "llm_connection_id" in parameters:
            conn = await require_ready_provider_connection(db, uuid.UUID(connection_id), "llm")
            target.update(resolve_connection_runtime(conn, "llm"))
        if "llm_model" in parameters:
            target["llm_model"] = parameters["llm_model"]
        available = target.get("llm_available_models")
        if available and target.get("llm_model") not in available:
            raise ValueError("experiment_model_unavailable")
        if connection_id:
            await attach_approved_quote(db, target, connection_id=connection_id,
                                        model=target["llm_model"], capability="llm")
        for key in ("temperature", "llm_max_output_tokens"):
            if key in parameters:
                target[key] = parameters[key]
        if prompt is not None:
            target["_evaluation_prompt"] = prompt
    elif module == "rerank" and any(k in parameters for k in ("rerank_model", "rerank_connection_id")):
        connection_id = parameters.get("rerank_connection_id", runtime.get("rerank_connection_id"))
        if "rerank_connection_id" in parameters:
            conn = await require_ready_provider_connection(db, uuid.UUID(connection_id), "rerank")
            runtime.update(resolve_connection_runtime(conn, "rerank"))
        if "rerank_model" in parameters:
            runtime["rerank_model"] = parameters["rerank_model"]
        if runtime.get("rerank_provider", "none") == "none":
            raise ValueError("experiment_rerank_disabled")
        available = runtime.get("rerank_available_models")
        if available and runtime.get("rerank_model") not in available:
            raise ValueError("experiment_model_unavailable")
        if connection_id:
            await attach_approved_quote(db, runtime, connection_id=connection_id,
                                        model=runtime["rerank_model"], capability="rerank")
            from app.services.model_price_service import runtime_quote_key
            quote_key = runtime_quote_key(connection_id, runtime["rerank_model"], "rerank")
            if not (runtime.get("approved_price_quotes") or {}).get(quote_key):
                raise ValueError("experiment_price_not_approved")
    runtime.update({k: v for k, v in parameters.items()
                    if k not in {"llm_connection_id", "llm_model", "llm_max_output_tokens", "temperature"}})
    runtime["_evaluation_modules"] = modules
    runtime["llm_fallback"] = None
    runtime["llm_fallbacks"] = None
    runtime["rerank_fallbacks"] = None
    return runtime
