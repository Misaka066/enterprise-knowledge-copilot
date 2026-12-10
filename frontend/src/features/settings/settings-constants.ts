import type { ModelPriceQuote, ProviderConnection, ProviderConnectionDraft } from "@/lib/api/types";

export type ProbeDraft = {
  capability: ProviderConnection["capabilities"][number];
  model: string;
  embeddingDim: string;
};

export type PriceDraft = {
  model: string;
  capability: ProviderConnection["capabilities"][number];
  billingMode: ModelPriceQuote["billing_mode"];
  currency: string;
  input: string;
  output: string;
  request: string;
  cacheRead: string;
  cacheWrite: string;
  sourceRef: string;
  costBasis: "provider_price" | "shadow_price";
};

export type SettingsTab = "workspace" | "members" | "connections" | "costs" | "advanced";

export const policyPresets = [
  { id: "economy", label: "节省成本", tokens: 2048, description: "适合简短问答，成本最低。" },
  { id: "balanced", label: "稳定均衡", tokens: 4096, description: "推荐，适合知识问答和工单处理。" },
  { id: "quality", label: "高质量", tokens: 8192, description: "适合长回答，成本和等待时间更高。" },
] as const;

export const providerKindLabels: Record<ProviderConnection["kind"], string> = {
  openai_compatible: "OpenAI 兼容接口",
  ark_multimodal: "火山方舟多模态向量",
  ollama: "Ollama（本地离线）",
  cohere: "Cohere",
  local_bge: "本地 BGE",
  dev: "演示模式",
};

export const providerCapabilityLabels: Record<ProviderConnection["capabilities"][number], string> = {
  llm: "对话生成（LLM）",
  embedding: "语义向量（Embedding）",
  rerank: "检索精排（Reranker）",
  vision: "视觉识图（Vision）",
  ocr: "文字识别（OCR）",
};

export const providerKindCapabilities: Record<
  ProviderConnection["kind"],
  ProviderConnection["capabilities"]
> = {
  openai_compatible: ["llm", "embedding", "rerank", "vision", "ocr"],
  ark_multimodal: ["embedding"],
  ollama: ["llm", "embedding"],
  cohere: ["rerank"],
  local_bge: ["embedding", "rerank"],
  dev: ["llm", "embedding", "rerank", "vision", "ocr"],
};

export const providerKindDefaults: Record<
  ProviderConnection["kind"],
  Pick<ProviderConnectionDraft, "base_url" | "capabilities">
> = {
  openai_compatible: { base_url: "https://api.openai.com/v1", capabilities: ["llm", "embedding"] },
  ark_multimodal: { base_url: "https://ark.cn-beijing.volces.com/api/v3", capabilities: ["embedding"] },
  ollama: { base_url: "http://host.docker.internal:11434", capabilities: ["llm", "embedding"] },
  cohere: { base_url: "https://api.cohere.com/v1", capabilities: ["rerank"] },
  local_bge: { base_url: "", capabilities: ["embedding", "rerank"] },
  dev: { base_url: "", capabilities: ["llm", "embedding"] },
};

export const providerStatusLabels: Record<ProviderConnection["status"], string> = {
  untested: "待检测",
  ready: "可用",
  auth_failed: "鉴权失败",
  unreachable: "无法连接",
  incompatible: "不兼容",
  timeout: "检测超时",
};

export const providerStatusVariant = (status: ProviderConnection["status"]) =>
  status === "ready" ? "success" as const : status === "untested" ? "neutral" as const : "error" as const;

export const usd = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  maximumFractionDigits: 6,
});

export const emptyConnectionDraft: ProviderConnectionDraft = {
  name: "",
  kind: "openai_compatible",
  base_url: "https://api.openai.com/v1",
  capabilities: ["llm", "embedding"],
  catalog_provider_id: "",
  api_key: "",
};

export const emptyProbeDraft = (connection: ProviderConnection): ProbeDraft => ({
  capability: connection.capabilities[0] ?? "llm",
  model: connection.available_models[0] ?? "",
  embeddingDim: "",
});

export const emptyPriceDraft = (connection: ProviderConnection): PriceDraft => ({
  model: connection.available_models[0] ?? "",
  capability: connection.capabilities[0] ?? "llm",
  billingMode: "per_token",
  currency: "USD",
  input: "",
  output: "",
  request: "",
  cacheRead: "",
  cacheWrite: "",
  sourceRef: "官方价格或合同",
  costBasis: "provider_price",
});
