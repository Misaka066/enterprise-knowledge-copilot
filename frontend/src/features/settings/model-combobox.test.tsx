import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ProviderConnection } from "@/lib/api/types";
import { ModelCombobox } from "./model-combobox";

const connection: ProviderConnection = {
  id: "conn-1",
  name: "Primary",
  kind: "openai_compatible",
  base_url: "https://example.test/v1",
  capabilities: ["llm"],
  status: "ready",
  api_key_configured: true,
  api_key_hint: "1234",
  credential_source: "database",
  available_models: ["deepseek-chat", "gpt-4o", "qwen-max"],
  discovered_models: ["deepseek-chat", "gpt-4o", "qwen-max"],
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

describe("ModelCombobox", () => {
  it("opens the full fetched model list via dropdown button even when input already has a value", () => {
    const onChange = vi.fn();
    render(
      <ModelCombobox
        label="默认对话模型名称"
        connection={connection}
        value="gpt-4o"
        onChange={onChange}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "展开「默认对话模型名称」模型列表" }));

    const listbox = screen.getByRole("listbox", { name: "默认对话模型名称候选模型" });
    expect(listbox).toBeInTheDocument();
    expect(screen.getByRole("option", { name: /gpt-4o/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("option", { name: /deepseek-chat/ })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: /qwen-max/ })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("option", { name: /qwen-max/ }));
    expect(onChange).toHaveBeenCalledWith("qwen-max");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("filters models as user types and supports keyboard selection", () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <ModelCombobox
        label="验证模型"
        connection={connection}
        value=""
        onChange={onChange}
      />,
    );

    const input = screen.getByRole("combobox", { name: "验证模型" });
    fireEvent.change(input, { target: { value: "deep" } });
    rerender(
      <ModelCombobox
        label="验证模型"
        connection={connection}
        value="deep"
        onChange={onChange}
      />,
    );

    expect(screen.getByRole("option", { name: /deepseek-chat/ })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /qwen-max/ })).not.toBeInTheDocument();

    fireEvent.keyDown(input, { key: "Enter" });
    expect(onChange).toHaveBeenLastCalledWith("deepseek-chat");
  });
});
