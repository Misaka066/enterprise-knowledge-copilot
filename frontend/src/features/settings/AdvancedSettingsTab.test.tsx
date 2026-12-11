import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AppSettings, ProviderConnection } from "@/lib/api/types";
import { AdvancedSettingsTab } from "./AdvancedSettingsTab";
import { withAllowlistDefaults } from "./redaction-allowlist-fields";

const llmConnA: ProviderConnection = {
  id: "conn-llm-a",
  name: "主供应商 A",
  kind: "openai_compatible",
  base_url: "https://a.test/v1",
  capabilities: ["llm", "embedding", "rerank"],
  status: "ready",
  api_key_configured: true,
  api_key_hint: "1111",
  credential_source: "database",
  available_models: ["gpt-4o", "gpt-4o-mini"],
  discovered_models: ["gpt-4o", "gpt-4o-mini"],
  verified_models: ["gpt-4o"],
  model_discovery_status: "ready",
  model_discovery_message: "连接可用。",
  models_refreshed_at: null,
  catalog_provider_id: "openai",
  environment_synced: false,
  last_tested_at: null,
  last_test_message: "连接可用。",
  is_read_only: false,
  created_at: "2026-07-15T00:00:00Z",
  updated_at: "2026-07-15T00:00:00Z",
};

const llmConnB: ProviderConnection = {
  ...llmConnA,
  id: "conn-llm-b",
  name: "备选供应商 B",
  available_models: ["deepseek-chat", "qwen-max"],
  discovered_models: ["deepseek-chat", "qwen-max"],
  verified_models: [],
};

const baseDraft: AppSettings = {
  llm_provider: "openai",
  llm_base_url: "https://api.openai.com/v1",
  llm_api_key_set: true,
  llm_model: "gpt-4o-mini",
  llm_pricing_mode: "catalog",
  llm_input_cost_per_million: 0,
  llm_output_cost_per_million: 0,
  llm_max_output_tokens: 4096,
  llm_connection_id: null,
  embedding_provider: "openai",
  embedding_base_url: "https://api.openai.com/v1",
  embedding_api_key_set: true,
  embedding_model: "text-embedding-3-small",
  embedding_dim: 1024,
  embedding_connection_id: null,
  rerank_provider: "none",
  rerank_base_url: "",
  rerank_api_key_set: false,
  rerank_model: "bge-reranker-v2-m3",
  rerank_connection_id: null,
  vector_top_k: 30,
  keyword_top_k: 30,
  rrf_k: 60,
  rerank_top_k: 8,
  fts_index_mode: "weighted_clean",
  keyword_search_mode: "bm25_section",
  keyword_section_weight: 0.35,
  enable_lexical_anchor_expansion: false,
  max_generation_context_chunks: 6,
  neighbor_expansion_chunks: 0,
  enable_query_rewrite: true,
  enable_verifier: true,
  enable_llm_contextualizer: false,
  enable_agentic: false,
  enable_graphrag: false,
  graph_auto_build: false,
  enable_regenerate: false,
  parser_profile: "auto",
  vision_provider: "dev",
  ocr_provider: "dev",
  vision_connection_id: null,
  ocr_connection_id: null,
  enable_vision_fallback: false,
  max_vision_calls_per_document: 10,
  max_daily_model_cost: 50,
  budget_date: "2026-12-02",
  daily_model_cost_spent: 0,
  daily_model_cost_reserved: 0,
  daily_model_cost_remaining: 50,
  assistant_entry_mode: "auto",
  redaction_allowlist: withAllowlistDefaults(undefined),
};

describe("AdvancedSettingsTab", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders plain Chinese labels with hover HelpTips and updates fields cleanly", () => {
    vi.useFakeTimers();
    const onChange = vi.fn();
    render(<AdvancedSettingsTab draft={baseDraft} connections={[]} onChange={onChange} />);

    expect(screen.getByLabelText("全文索引模式")).toHaveValue("weighted_clean");
    expect(screen.getByLabelText("关键词排序算法")).toHaveValue("bm25_section");

    const tipButton = screen.getByRole("button", { name: "查看「关键词排序算法」说明" });
    fireEvent.mouseEnter(tipButton);
    act(() => {
      vi.advanceTimersByTime(120);
    });
    expect(screen.getByText(/自动提高稀有专业词权重/)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("同小节聚合权重"), { target: { value: "0.4" } });
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ keyword_section_weight: 0.4 }));
  });

  it("ignores clicks on a switch HelpTip without toggling the switch state", () => {
    const onChange = vi.fn();
    render(<AdvancedSettingsTab draft={baseDraft} connections={[]} onChange={onChange} />);

    const tipButton = screen.getByRole("button", { name: "查看「按需专业词补充」说明" });
    fireEvent.click(tipButton);
    expect(onChange).not.toHaveBeenCalled();

    fireEvent.click(screen.getByLabelText("按需专业词补充"));
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ enable_lexical_anchor_expansion: true }));
  });

  it("lets admins pick fetched models from a dropdown and manage fallback provider routes", () => {
    const onChange = vi.fn();
    render(
      <AdvancedSettingsTab
        draft={{ ...baseDraft, llm_connection_id: llmConnA.id, llm_fallback_routes: [] }}
        connections={[llmConnA, llmConnB]}
        onChange={onChange}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "展开「默认对话模型名称」模型列表" }));
    fireEvent.click(screen.getByRole("option", { name: /^gpt-4o\s+目录/ }));
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ llm_model: "gpt-4o" }));

    const addButtons = screen.getAllByRole("button", { name: /添加备选/ });
    // Second FallbackRoutesEditor is for LLM chat fallbacks.
    fireEvent.click(addButtons[1]);
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({
        llm_fallback_routes: [{ connection_id: llmConnB.id, model: "deepseek-chat" }],
      }),
    );
  });
});
