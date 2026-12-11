import { fireEvent, render, screen } from "@testing-library/react";
import type { ComponentProps } from "react";
import { describe, expect, it, vi } from "vitest";
import type { WorkspaceAiPolicy } from "@/lib/api/types";
import { WorkspacePolicyTab } from "./WorkspacePolicyTab";

const policy: WorkspaceAiPolicy = {
  workspace_id: "workspace",
  daily_budget: 10,
  soft_threshold_percent: 80,
  hard_threshold_percent: 120,
  primary_provider: "openai",
  primary_model: "primary",
  fallback_provider: "openai",
  fallback_model: "fallback",
  primary_connection_id: "primary-id",
  fallback_connection_id: "fallback-id",
  max_prompt_tokens: 6000,
  max_output_tokens: 4096,
  override_until: null,
  override_reason: null,
};

function renderPolicy(overrides: Partial<ComponentProps<typeof WorkspacePolicyTab>> = {}) {
  return render(
    <WorkspacePolicyTab
      policy={policy}
      connections={[]}
      canEdit
      isPlatformAdmin
      validationError=""
      update={vi.fn()}
      {...overrides}
    />,
  );
}

describe("WorkspacePolicyTab", () => {
  it("changes the selected output preset", () => {
    const update = vi.fn();
    renderPolicy({ update });

    fireEvent.click(screen.getByRole("button", { name: /高质量/ }));

    expect(update).toHaveBeenCalledWith("max_output_tokens", 8192);
  });

  it("shows validation feedback beside the fields it affects", () => {
    renderPolicy({ validationError: "暂停阈值必须高于节省阈值" });

    expect(screen.getByText("暂停阈值必须高于节省阈值")).toBeInTheDocument();
  });

  it("exposes fetched models as a searchable dropdown and shows inherited failover order", () => {
    const update = vi.fn();
    renderPolicy({
      update,
      connections: [
        {
          id: "primary-id",
          name: "主供应商",
          kind: "openai_compatible",
          base_url: "https://a.test/v1",
          capabilities: ["llm"],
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
          catalog_provider_id: null,
          environment_synced: false,
          last_tested_at: null,
          last_test_message: "连接可用。",
          is_read_only: false,
          created_at: "2026-07-15T00:00:00Z",
          updated_at: "2026-07-15T00:00:00Z",
        },
        {
          id: "fallback-id",
          name: "备用供应商",
          kind: "openai_compatible",
          base_url: "https://b.test/v1",
          capabilities: ["llm"],
          status: "ready",
          api_key_configured: true,
          api_key_hint: "2222",
          credential_source: "database",
          available_models: ["deepseek-chat"],
          discovered_models: ["deepseek-chat"],
          verified_models: [],
          model_discovery_status: "ready",
          model_discovery_message: "连接可用。",
          models_refreshed_at: null,
          catalog_provider_id: null,
          environment_synced: false,
          last_tested_at: null,
          last_test_message: "连接可用。",
          is_read_only: false,
          created_at: "2026-07-15T00:00:00Z",
          updated_at: "2026-07-15T00:00:00Z",
        },
      ],
      platformFallbackRoutes: [{ connection_id: "fallback-id", model: "deepseek-chat" }],
    });

    fireEvent.click(screen.getByRole("button", { name: "展开「日常使用的模型」模型列表" }));
    fireEvent.click(screen.getByRole("option", { name: /gpt-4o-mini/ }));
    expect(update).toHaveBeenCalledWith("primary_model", "gpt-4o-mini");
    expect(screen.getByText(/故障自动切换顺位/)).toHaveTextContent("备用供应商 / fallback（工作区优先备选） → 备用供应商 / deepseek-chat（平台备选 1）");
  });
});
