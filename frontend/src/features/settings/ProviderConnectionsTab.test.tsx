import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ProviderConnection } from "@/lib/api/types";

const { createProviderConnection, deleteProviderConnection, clearProviderCredential, testProviderConnection, updateProviderConnection, hookState } = vi.hoisted(() => ({
  createProviderConnection: vi.fn(),
  deleteProviderConnection: vi.fn(),
  clearProviderCredential: vi.fn(),
  testProviderConnection: vi.fn(),
  updateProviderConnection: vi.fn(),
  hookState: {
    connections: [] as ProviderConnection[],
    priceQuotes: [],
    refreshConnections: vi.fn(async () => undefined),
    refreshPrices: vi.fn(async () => undefined),
  },
}));

vi.mock("@/lib/api/domains/providers", () => ({
  approveModelPrice: vi.fn(),
  clearProviderCredential,
  createManualModelPrice: vi.fn(),
  createProviderConnection,
  deleteProviderConnection,
  rejectModelPrice: vi.fn(),
  replaceProviderCredential: vi.fn(),
  syncModelPrices: vi.fn(),
  testProviderConnection,
  updateProviderConnection,
}));

vi.mock("./use-provider-connections", () => ({
  useProviderConnections: () => hookState,
}));

import { ProviderConnectionsTab } from "./ProviderConnectionsTab";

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
  available_models: ["model-a"],
  discovered_models: ["model-a"],
  verified_models: [],
  model_discovery_status: "ready",
  model_discovery_message: "连接可用。",
  models_refreshed_at: null,
  catalog_provider_id: "openai",
  environment_synced: false,
  last_tested_at: null,
  last_test_message: "尚未检测连接。",
  is_read_only: false,
  created_at: "2026-07-15T00:00:00Z",
  updated_at: "2026-07-15T00:00:00Z",
};

function renderTab(onError = vi.fn(), onNotice = vi.fn()) {
  render(<ProviderConnectionsTab token="token" onError={onError} onNotice={onNotice} />);
  return { onError, onNotice };
}

function openCreateDrawer() {
  fireEvent.click(screen.getByRole("button", { name: "新建连接" }));
}

function openConnectionDrawer() {
  fireEvent.click(screen.getByRole("button", { name: "配置" }));
}

describe("ProviderConnectionsTab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    hookState.connections = [connection];
    hookState.priceQuotes = [];
  });

  it("renders a compact connection list and opens a configuration drawer", () => {
    renderTab();

    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.getByText("Primary")).toBeInTheDocument();
    openConnectionDrawer();

    expect(screen.getByRole("dialog", { name: "Primary" })).toBeInTheDocument();
    expect(screen.getByLabelText("连接名称")).toHaveValue("Primary");
  });

  it("shows a failed provider test in the drawer and clears it on reopen", async () => {
    testProviderConnection.mockRejectedValueOnce(new Error("provider unavailable"));
    const { onError } = renderTab();
    openConnectionDrawer();

    fireEvent.click(screen.getByRole("button", { name: "刷新模型列表" }));

    const drawer = within(screen.getByRole("dialog", { name: "Primary" }));
    expect(await drawer.findByRole("alert")).toHaveTextContent("provider unavailable");
    expect(onError).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "刷新模型列表" })).not.toBeDisabled();

    fireEvent.click(drawer.getByRole("button", { name: "关闭" }));
    openConnectionDrawer();
    expect(within(screen.getByRole("dialog", { name: "Primary" })).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("keeps the creation draft when creation fails", async () => {
    createProviderConnection.mockRejectedValueOnce(new Error("connection rejected"));
    renderTab();
    openCreateDrawer();

    fireEvent.change(screen.getByLabelText("连接名称"), { target: { value: "Team Gateway" } });
    fireEvent.change(screen.getByLabelText("Provider 地址"), { target: { value: "https://gateway.test/v1" } });
    fireEvent.change(screen.getByLabelText("API Key"), { target: { value: "draft-key" } });
    fireEvent.click(screen.getByRole("button", { name: "创建模型连接" }));

    const drawer = within(screen.getByRole("dialog", { name: "新建模型连接" }));
    expect(await drawer.findByRole("alert")).toHaveTextContent("connection rejected");
    expect(screen.getByLabelText("连接名称")).toHaveValue("Team Gateway");
    expect(screen.getByLabelText("Provider 地址")).toHaveValue("https://gateway.test/v1");
    expect(screen.getByLabelText("API Key")).toHaveValue("draft-key");
    expect(hookState.refreshConnections).not.toHaveBeenCalled();
  });

  it("closes the creation drawer after a successful connection save", async () => {
    createProviderConnection.mockResolvedValueOnce({ id: "new-connection" });
    const { onNotice } = renderTab();
    openCreateDrawer();

    fireEvent.change(screen.getByLabelText("连接名称"), { target: { value: "Team Gateway" } });
    fireEvent.click(screen.getByRole("button", { name: "创建模型连接" }));

    await waitFor(() => expect(hookState.refreshConnections).toHaveBeenCalledOnce());
    expect(onNotice).toHaveBeenCalledWith("模型连接已创建；模型目录检测结果已显示在连接详情中。");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "新建模型连接" })).not.toBeInTheDocument());
  });

  it("updates connection metadata from the drawer", async () => {
    updateProviderConnection.mockResolvedValueOnce(connection);
    renderTab();
    openConnectionDrawer();

    fireEvent.change(screen.getByLabelText("连接名称"), { target: { value: "Updated Primary" } });
    fireEvent.click(screen.getByRole("button", { name: "保存连接" }));

    await waitFor(() => expect(updateProviderConnection).toHaveBeenCalledWith("token", connection.id, expect.objectContaining({ name: "Updated Primary" })));
  });

  it("shows the provider result instead of a false refresh success", async () => {
    testProviderConnection.mockResolvedValueOnce({
      status: "ready",
      message: "上次检测连接可用。",
      model_discovery_status: "timeout",
      model_discovery_message: "模型目录刷新超时。",
    });
    const { onNotice } = renderTab();
    openConnectionDrawer();

    fireEvent.click(screen.getByRole("button", { name: "刷新模型列表" }));

    const drawer = within(screen.getByRole("dialog", { name: "Primary" }));
    expect(await drawer.findByRole("alert")).toHaveTextContent("模型目录刷新超时。");
    expect(hookState.refreshConnections).toHaveBeenCalledOnce();
    expect(onNotice).not.toHaveBeenCalled();
  });

  it("requires the exact connection name before deletion", async () => {
    deleteProviderConnection.mockResolvedValueOnce(undefined);
    renderTab();
    openConnectionDrawer();

    fireEvent.click(screen.getByRole("button", { name: "删除连接" }));
    const confirmButton = screen.getByRole("button", { name: "确认删除连接" });
    expect(confirmButton).toBeDisabled();
    expect(deleteProviderConnection).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("输入名称以确认"), { target: { value: "Primary" } });
    fireEvent.click(confirmButton);

    await waitFor(() => expect(deleteProviderConnection).toHaveBeenCalledWith("token", connection.id));
    expect(hookState.refreshConnections).toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Primary" })).not.toBeInTheDocument());
  });

  it("shows credential deletion errors in the confirmation and allows another attempt", async () => {
    clearProviderCredential.mockRejectedValueOnce(new Error("凭据删除失败"));
    clearProviderCredential.mockResolvedValueOnce(undefined);
    renderTab();
    openConnectionDrawer();

    fireEvent.click(screen.getByRole("button", { name: "删除密钥" }));
    expect(clearProviderCredential).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "确认删除密钥" }));

    const dialog = within(screen.getByRole("dialog", { name: "删除 API Key" }));
    expect(await dialog.findByRole("alert")).toHaveTextContent("凭据删除失败");
    await waitFor(() => expect(clearProviderCredential).toHaveBeenCalledWith("token", connection.id));
    expect(within(screen.getByRole("dialog", { name: "Primary" })).queryByRole("alert")).not.toBeInTheDocument();

    fireEvent.click(dialog.getByRole("button", { name: "取消" }));
    fireEvent.click(screen.getByRole("button", { name: "删除密钥" }));
    const reopened = within(screen.getByRole("dialog", { name: "删除 API Key" }));
    expect(reopened.queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.click(reopened.getByRole("button", { name: "确认删除密钥" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "删除 API Key" })).not.toBeInTheDocument());
  });

  it("lets admins expand, search, and pick discovered models in the connection drawer", () => {
    hookState.connections = [
      {
        ...connection,
        available_models: ["deepseek-chat", "gpt-4o", "qwen-max"],
        discovered_models: ["deepseek-chat", "gpt-4o", "qwen-max"],
        verified_models: ["gpt-4o"],
      },
    ];
    renderTab();
    openConnectionDrawer();

    fireEvent.click(screen.getByRole("button", { name: /下拉查看全部/ }));
    fireEvent.change(screen.getByLabelText("筛选已获取模型"), { target: { value: "qwen" } });
    fireEvent.click(screen.getByRole("button", { name: /qwen-max/ }));
    expect(screen.getByRole("combobox", { name: "验证模型" })).toHaveValue("qwen-max");

    fireEvent.click(screen.getByRole("button", { name: "展开「验证模型」模型列表" }));
    fireEvent.click(screen.getByRole("option", { name: /deepseek-chat/ }));
    expect(screen.getByRole("combobox", { name: "验证模型" })).toHaveValue("deepseek-chat");
  });
});
