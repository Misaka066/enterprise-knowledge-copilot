vi.mock("next/navigation", () => ({ useParams: () => ({ id: "kb-1" }) }));
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Permission, WorkspaceMember } from "@/lib/api/types";

const api = vi.hoisted(() => ({
  grantPermission: vi.fn(),
  listPermissions: vi.fn(),
  revokePermission: vi.fn(),
  listWorkspaceMembers: vi.fn(),
  canManageMembers: true,
}));

vi.mock("@/lib/api/domains/knowledge-bases", () => ({
  grantPermission: api.grantPermission,
  listPermissions: api.listPermissions,
  revokePermission: api.revokePermission,
}));
vi.mock("@/lib/api/domains/workspaces", () => ({ listWorkspaceMembers: api.listWorkspaceMembers }));
vi.mock("@/components/app-session-provider", () => ({
  useAppSession: () => ({
    status: "authenticated",
    token: "token",
    user: { id: "admin", role: "admin" },
  }),
}));
vi.mock("@/components/kb-workspace-context", () => ({
  useKbWorkspace: () => ({ knowledgeBase: { workspace_id: "workspace-1", can_manage_members: api.canManageMembers } }),
}));

import PermissionsPage from "./page";

const owner: Permission = {
  user_id: "owner-1",
  email: "owner@example.com",
  display_name: "Owner",
  role: "user",
  level: "owner",
  can_consume_ai: true,
};
const writer: Permission = {
  user_id: "writer-1",
  email: "writer@example.com",
  display_name: "Writer",
  role: "user",
  level: "write",
  can_consume_ai: false,
};
const members: WorkspaceMember[] = [
  { user_id: owner.user_id, email: owner.email, display_name: owner.display_name, role: "owner" },
  { user_id: writer.user_id, email: writer.email, display_name: writer.display_name, role: "member" },
  { user_id: "candidate-1", email: "candidate@example.com", display_name: "Candidate", role: "member" },
];

describe("PermissionsPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.canManageMembers = true;
    api.listPermissions.mockResolvedValue([owner, writer]);
    api.listWorkspaceMembers.mockResolvedValue(members);
    api.grantPermission.mockResolvedValue({ status: "granted" });
    api.revokePermission.mockResolvedValue(undefined);
  });

  it("adds members from a dialog and excludes users who already have permission", async () => {
    render(<PermissionsPage />);
    await screen.findByText(owner.email);
    fireEvent.click(screen.getByRole("button", { name: "添加成员" }));
    const dialog = await screen.findByRole("dialog", { name: "添加成员" });
    const memberSelect = within(dialog).getByLabelText("工作区成员");

    expect(memberSelect).toHaveValue("");
    expect(within(dialog).getByRole("option", { name: /candidate@example.com/ })).toBeInTheDocument();
    expect(within(dialog).queryByRole("option", { name: /owner@example.com/ })).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "保存权限" })).toBeDisabled();
  });

  it("sends AI consume capability only when the dialog checkbox is selected", async () => {
    api.listPermissions
      .mockResolvedValueOnce([owner, writer])
      .mockResolvedValueOnce([owner, writer]);
    render(<PermissionsPage />);
    await screen.findByText(owner.email);
    fireEvent.click(screen.getByRole("button", { name: "添加成员" }));
    const dialog = await screen.findByRole("dialog", { name: "添加成员" });
    fireEvent.change(within(dialog).getByLabelText("工作区成员"), { target: { value: "candidate-1" } });
    fireEvent.click(within(dialog).getByLabelText("允许 AI 消费"));
    fireEvent.click(within(dialog).getByRole("button", { name: "保存权限" }));

    await waitFor(() => expect(api.grantPermission).toHaveBeenCalledWith(
      "token",
      "kb-1",
      { user_id: "candidate-1", level: "read", can_consume_ai: true },
    ));
  });

  it("protects the only owner and confirms independent permission edits", async () => {
    render(<PermissionsPage />);
    await screen.findByText(owner.email);

    const revokeButtons = screen.getAllByRole("button", { name: "移除" });
    expect(revokeButtons[0]).toBeDisabled();
    expect(screen.getByText("唯一所有者")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(`设置 ${writer.email} 的知识库权限`), { target: { value: "owner" } });
    const writerRow = screen.getByRole("row", { name: new RegExp(writer.email) });
    fireEvent.click(within(writerRow).getByRole("button", { name: "保存" }));
    expect(api.grantPermission).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "确认保存权限" }));

    await waitFor(() => expect(api.grantPermission).toHaveBeenCalledWith("token", "kb-1", { user_id: writer.user_id, level: "owner", can_consume_ai: false }));
  });

  it("shows a narrow 403 without management actions when the KB cannot be managed", async () => {
    api.canManageMembers = false;
    render(<PermissionsPage />);

    expect(screen.getByText(/403 权限不足/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "添加成员" })).not.toBeInTheDocument();
    expect(api.listPermissions).not.toHaveBeenCalled();
  });
});
