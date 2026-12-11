import type { AppSettings, AppSettingsUpdate, WorkspaceAiPolicy } from "@/lib/api/types";

const editableSettingsKeys = [
  "llm_provider",
  "llm_base_url",
  "llm_model",
  "llm_max_output_tokens",
  "llm_connection_id",
  "llm_fallback_routes",
  "llm_pricing_mode",
  "llm_input_cost_per_million",
  "llm_output_cost_per_million",
  "router_provider",
  "router_base_url",
  "router_model",
  "embedding_provider",
  "embedding_base_url",
  "embedding_model",
  "embedding_connection_id",
  "vector_top_k",
  "keyword_top_k",
  "rrf_k",
  "rerank_top_k",
  "rerank_pool_size",
  "fts_index_mode",
  "keyword_search_mode",
  "keyword_section_weight",
  "enable_lexical_anchor_expansion",
  "rerank_provider",
  "rerank_base_url",
  "rerank_model",
  "rerank_connection_id",
  "rerank_fallback_routes",
  "enable_query_rewrite",
  "enable_verifier",
  "enable_llm_contextualizer",
  "enable_agentic",
  "enable_graphrag",
  "graph_auto_build",
  "enable_regenerate",
  "parser_profile",
  "vision_provider",
  "ocr_provider",
  "vision_connection_id",
  "ocr_connection_id",
  "enable_vision_fallback",
  "max_vision_calls_per_document",
  "max_generation_context_chunks",
  "neighbor_expansion_chunks",
  "max_daily_model_cost",
  "assistant_entry_mode",
  "redaction_allowlist",
] as const satisfies readonly (keyof AppSettingsUpdate)[];

const editablePolicyKeys = [
  "daily_budget",
  "soft_threshold_percent",
  "hard_threshold_percent",
  "primary_connection_id",
  "primary_model",
  "fallback_connection_id",
  "fallback_model",
  "max_prompt_tokens",
  "max_output_tokens",
] as const satisfies readonly (keyof WorkspaceAiPolicy)[];

export type WorkspacePolicyUpdate = Pick<
  WorkspaceAiPolicy,
  (typeof editablePolicyKeys)[number]
>;

export function createSettingsUpdate(settings: AppSettings): AppSettingsUpdate {
  const entries = editableSettingsKeys.map((key) => {
    if (key === "llm_fallback_routes" || key === "rerank_fallback_routes") {
      const cleaned = (settings[key] ?? [])
        .map((item) => ({
          connection_id: item.connection_id.trim(),
          model: item.model.trim(),
        }))
        .filter((item) => item.connection_id && item.model);
      return [key, cleaned];
    }
    return [key, settings[key]];
  });
  return Object.fromEntries(entries) as AppSettingsUpdate;
}

export function platformSettingsError(settings: AppSettings | null): string {
  if (!settings) return "";
  for (const [routes, label] of [
    [settings.llm_fallback_routes ?? [], "对话备选模型"],
    [settings.rerank_fallback_routes ?? [], "精排备选模型"],
  ] as const) {
    for (let index = 0; index < routes.length; index += 1) {
      const route = routes[index];
      if (!route.connection_id.trim() || !route.model.trim()) {
        return `${label}第 ${index + 1} 项必须同时选择供应商连接和模型名称。`;
      }
    }
  }
  return "";
}

export function mergeSettingsUpdate(
  settings: AppSettings,
  update: AppSettingsUpdate,
): AppSettings {
  return { ...settings, ...update };
}

export function createPolicyUpdate(policy: WorkspaceAiPolicy): WorkspacePolicyUpdate {
  return Object.fromEntries(
    editablePolicyKeys.map((key) => [key, policy[key]]),
  ) as WorkspacePolicyUpdate;
}

export function mergePolicyUpdate(
  policy: WorkspaceAiPolicy,
  update: WorkspacePolicyUpdate,
): WorkspaceAiPolicy {
  return { ...policy, ...update };
}

export function policyError(policy: WorkspaceAiPolicy | null): string {
  if (!policy) return "";
  if (policy.soft_threshold_percent < 1 || policy.soft_threshold_percent > 100) {
    return "降级阈值必须在 1% 到 100% 之间。";
  }
  if (policy.hard_threshold_percent <= policy.soft_threshold_percent) {
    return "熔断阈值必须高于降级阈值。";
  }
  if (policy.hard_threshold_percent < 101 || policy.hard_threshold_percent > 300) {
    return "熔断阈值必须在 101% 到 300% 之间。";
  }
  if (policy.max_output_tokens < 256 || policy.max_output_tokens > 16384) {
    return "最大输出必须在 256 到 16384 token 之间。";
  }
  if (policy.max_prompt_tokens < 1024 || policy.max_prompt_tokens > 32000) {
    return "单次回答可使用的资料上限必须在 1024 到 32000 token 之间。";
  }
  // 与后端对齐：连接与模型必须成对；两者都留空时回退平台默认模型，允许保存。
  if (policy.primary_connection_id && !policy.primary_model.trim()) {
    return "配置日常连接时必须同时配置日常模型。";
  }
  if (policy.fallback_connection_id && !policy.fallback_model.trim()) {
    return "配置备用连接时必须同时配置备用模型。";
  }
  if (
    policy.daily_budget > 0
    && (!policy.primary_connection_id || !policy.primary_model.trim())
  ) {
    return "启用预算保护时必须选择日常连接和模型。";
  }
  if (
    policy.daily_budget > 0
    && (!policy.fallback_connection_id || !policy.fallback_model.trim())
  ) {
    return "启用预算保护时必须选择备用连接和模型。";
  }
  return "";
}

export function isDirty<T>(saved: T | null, draft: T | null): boolean {
  return Boolean(saved && draft && JSON.stringify(saved) !== JSON.stringify(draft));
}
