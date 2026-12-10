import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Memory } from "@/lib/api/types";

const api = vi.hoisted(() => ({
  clearPrivateMemories: vi.fn(),
  confirmMemory: vi.fn(),
  deleteMemory: vi.fn(),
  listMemories: vi.fn(),
  rejectMemory: vi.fn(),
}));

vi.mock("@/lib/api/domains/memories", () => api);
vi.mock("@/components/app-session-provider", () => ({
  useAppSession: () => ({
    status: "authenticated",
    token: "token",
    workspaces: [],
  }),
}));

import MemoriesPage from "./page";

const memory: Memory = {
  id: "memory-1",
  scope: "global_private",
  workspace_id: null,
  memory_type: "preference",
  memory_key: "response_style",
  value: "始终使用简洁中文",
  confidence: 1,
  status: "active",
  source_message_id: null,
  source_agent_run_id: null,
  expires_at: null,
  created_at: "2026-07-16T00:00:00Z",
};

describe("MemoriesPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.listMemories.mockResolvedValue([memory]);
    api.clearPrivateMemories.mockResolvedValue(undefined);
    api.deleteMemory.mockResolvedValue(undefined);
    api.rejectMemory.mockResolvedValue({ ...memory, status: "rejected", value: "" });
  });

  it("shows the affected count and clears memories only after confirmation", async () => {
    render(<MemoriesPage />);
    await screen.findByText(memory.value);

    fireEvent.click(screen.getByRole("button", { name: "清空个人记忆" }));
    expect(screen.getByText(/永久删除当前账户的 1 条个人记忆/)).toBeInTheDocument();
    expect(api.clearPrivateMemories).not.toHaveBeenCalled();

    api.listMemories.mockResolvedValueOnce([]);
    fireEvent.click(screen.getByRole("button", { name: "确认清空" }));

    await waitFor(() => expect(api.clearPrivateMemories).toHaveBeenCalledWith("token"));
    expect(await screen.findByText("个人记忆已清空。")).toBeInTheDocument();
    expect(screen.getByText("尚无可用记忆")).toBeInTheDocument();
  });

  it("requires confirmation before rejecting an incorrect memory", async () => {
    render(<MemoriesPage />);
    await screen.findByText(memory.value);

    fireEvent.click(screen.getByRole("button", { name: "标记错误" }));
    expect(screen.getByText(/保留不可逆指纹/)).toBeInTheDocument();
    expect(api.rejectMemory).not.toHaveBeenCalled();

    api.listMemories.mockResolvedValueOnce([]);
    fireEvent.click(screen.getByRole("button", { name: "确认标记错误" }));

    await waitFor(() => expect(api.rejectMemory).toHaveBeenCalledWith("token", memory.id));
    expect(screen.getByText(/已阻止自动重新学习/)).toBeInTheDocument();
  });
  it("keeps conflicting values inactive until explicitly confirmed", async () => {
    const pending = { ...memory, id: "pending-1", status: "pending_conflict", value: "详细" };
    api.listMemories.mockResolvedValue([memory, pending]);
    api.confirmMemory.mockResolvedValue({ ...pending, status: "active" });
    render(<MemoriesPage />);
    await screen.findByText("待确认冲突");
    expect(screen.getByText(/此内容尚未用于回答/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认新值" }));
    expect(api.confirmMemory).not.toHaveBeenCalled();
    api.listMemories.mockResolvedValueOnce([{ ...pending, status: "active" }]);
    fireEvent.click(screen.getByRole("button", { name: "确认采用" }));
    await waitFor(() => expect(api.confirmMemory).toHaveBeenCalledWith("token", pending.id));
    expect(await screen.findByText(/新的记忆已确认/)).toBeInTheDocument();
  });

  it("displays applicability conditions, exclusions, and evidence quotes for scoped preferences", async () => {
    const scoped: Memory = {
      ...memory,
      id: "scoped-1",
      memory_key: "v3:pref:language:cond:abc",
      value: "英文",
      metadata: {
        version: 3,
        attribute: "language",
        scope_kind: "conditional",
        condition_label: "客户周报",
        excluded_conditions: ["国内客户周报"],
        evidence_quote: "客户周报照旧用英文。",
        effective_from: "2026-11-22T16:00:00Z",
      },
    };
    api.listMemories.mockResolvedValue([scoped]);
    render(<MemoriesPage />);
    expect(await screen.findByText(/适用条件：客户周报 · 排除：国内客户周报/)).toBeInTheDocument();
    expect(screen.getByText(/原话依据：“客户周报照旧用英文。”/)).toBeInTheDocument();
    expect(screen.getByText(/生效：2026\/11\/23/)).toBeInTheDocument();
  });

});
