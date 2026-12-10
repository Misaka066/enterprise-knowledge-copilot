import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeBase } from "@/lib/api/types";

const api = vi.hoisted(() => ({
  createKnowledgeBase: vi.fn(),
  deleteKnowledgeBase: vi.fn(),
  getKnowledgeBaseDeletionImpact: vi.fn(),
  listKnowledgeBases: vi.fn(),
  updateKnowledgeBase: vi.fn(),
}));

const session = vi.hoisted(() => ({
  status: "authenticated",
  token: "token",
  currentWorkspaceId: "workspace",
  currentWorkspace: { id: "workspace", name: "工作区", workspace_type: "team" },
  workspaces: [{ id: "workspace", name: "工作区", workspace_type: "team" }],
  error: "",
  refreshWorkspaces: vi.fn(),
}));

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock("next/link", () => ({
  default: ({ children, ...props }: React.AnchorHTMLAttributes<HTMLAnchorElement>) => <a {...props}>{children}</a>,
}));
vi.mock("@/components/app-session-provider", () => ({ useAppSession: () => session }));
vi.mock("@/components/ui/dropdown-menu", () => ({
  DropdownMenu: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  dropdownItemClassName: "",
}));
vi.mock("@/lib/api/domains/knowledge-bases", () => api);

import KnowledgeBasePage from "./page";

const knowledgeBase: KnowledgeBase = {
  id: "kb",
  workspace_id: "workspace",
  workspace_name: "工作区",
  name: "制度库",
  description: "制度资料",
  embedding_model: "dev-embedding",
  status: "active",
  document_count: 1,
  current_user_permission: "owner",
  publish_policy: "auto",
  enabled_tools: [],
  can_manage_members: true,
  created_at: "2026-07-22T00:00:00Z",
  updated_at: "2026-07-22T00:00:00Z",
};

function openDeleteDialog() {
  fireEvent.click(screen.getByRole("menuitem", { name: "删除知识库" }));
}

describe("KnowledgeBasePage deletion confirmation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.listKnowledgeBases.mockResolvedValue([knowledgeBase]);
    api.createKnowledgeBase.mockResolvedValue(knowledgeBase);
    api.deleteKnowledgeBase.mockResolvedValue(undefined);
    api.updateKnowledgeBase.mockResolvedValue(knowledgeBase);
  });

  it("keeps permanent deletion disabled when active work remains", async () => {
    api.getKnowledgeBaseDeletionImpact.mockResolvedValue({
      knowledge_base_id: "kb",
      documents: 1,
      conversations: 0,
      agent_runs: 1,
      active_agent_runs: 1,
      service_tickets: 0,
      unreconciled_external_writes: 0,
    });
    render(<KnowledgeBasePage />);

    await screen.findByText("制度库");
    openDeleteDialog();
    await screen.findByText(/有 1 个任务仍在进行中/);
    fireEvent.change(screen.getByLabelText("输入名称以确认"), { target: { value: "制度库" } });

    expect(screen.getByRole("button", { name: "永久删除" })).toBeDisabled();
    expect(api.deleteKnowledgeBase).not.toHaveBeenCalled();
  });

  it("keeps permanent deletion disabled when impact loading fails", async () => {
    api.getKnowledgeBaseDeletionImpact.mockRejectedValue(new Error("network"));
    render(<KnowledgeBasePage />);

    await screen.findByText("制度库");
    openDeleteDialog();
    expect(await screen.findByText("无法统计删除影响，请关闭后重试。")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("输入名称以确认"), { target: { value: "制度库" } });

    expect(screen.getByRole("button", { name: "永久删除" })).toBeDisabled();
  });

  it("allows a fully confirmed deletion when the impact is clear", async () => {
    api.getKnowledgeBaseDeletionImpact.mockResolvedValue({
      knowledge_base_id: "kb",
      documents: 0,
      conversations: 0,
      agent_runs: 0,
      active_agent_runs: 0,
      service_tickets: 0,
      unreconciled_external_writes: 0,
    });
    render(<KnowledgeBasePage />);

    await screen.findByText("制度库");
    openDeleteDialog();
    await screen.findByText("0 份文档及解析内容");
    fireEvent.change(screen.getByLabelText("输入名称以确认"), { target: { value: "制度库" } });
    fireEvent.click(screen.getByRole("button", { name: "永久删除" }));

    await waitFor(() => expect(api.deleteKnowledgeBase).toHaveBeenCalledWith("token", "kb"));
  });

  it("renames a knowledge base through an in-page dialog", async () => {
    render(<KnowledgeBasePage />);

    await screen.findByText("制度库");
    fireEvent.click(screen.getByRole("menuitem", { name: "重命名" }));
    const dialog = await screen.findByRole("dialog", { name: "重命名知识库" });
    expect(within(dialog).getByLabelText("知识库名称")).toHaveValue("制度库");

    fireEvent.change(within(dialog).getByLabelText("知识库名称"), {
      target: { value: "新的制度库" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存名称" }));

    await waitFor(() => {
      expect(api.updateKnowledgeBase).toHaveBeenCalledWith("token", "kb", { name: "新的制度库" });
    });
  });

  it("links the knowledge base title directly to its documents page", async () => {
    render(<KnowledgeBasePage />);

    const link = await screen.findByRole("link", { name: "制度库" });
    expect(link).toHaveAttribute("href", "/kb/kb/documents");
  });
});
