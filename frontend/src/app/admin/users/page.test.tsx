import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { User } from "@/lib/api/types";

const state = vi.hoisted(() => ({
  session: {
    status: "authenticated",
    token: "token",
    user: { id: "admin", email: "admin@example.com", display_name: "Admin", role: "admin", is_active: true },
  } as any,
  listUsers: vi.fn(),
  updateUser: vi.fn(),
  createUser: vi.fn(),
  deactivateUser: vi.fn(),
  resetUserPassword: vi.fn(),
  updateUserBudget: vi.fn(),
}));

vi.mock("@/components/app-session-provider", () => ({ useAppSession: () => state.session }));
vi.mock("@/lib/api/domains/auth", () => ({
  listUsers: state.listUsers,
  updateUser: state.updateUser,
  createUser: state.createUser,
  deactivateUser: state.deactivateUser,
  resetUserPassword: state.resetUserPassword,
  updateUserBudget: state.updateUserBudget,
}));

import UsersAdminPage from "./page";

const regularUser: User = {
  id: "user-1",
  email: "user@example.com",
  display_name: "User",
  role: "user",
  is_active: true,
};

describe("UsersAdminPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.session.status = "authenticated";
    state.session.token = "token";
    state.session.user = { id: "admin", email: "admin@example.com", display_name: "Admin", role: "admin", is_active: true };
    state.listUsers.mockResolvedValue([regularUser]);
  });

  it("shows a Chinese 403 and never loads users for a non-admin", () => {
    state.session.user = { ...regularUser };
    render(<UsersAdminPage />);

    expect(screen.getByText(/403 权限不足/)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "用户管理" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "创建用户" })).not.toBeInTheDocument();
    expect(state.listUsers).not.toHaveBeenCalled();
  });

  it("saves role changes through the user table", async () => {
    state.updateUser.mockResolvedValue({ ...regularUser, role: "admin" });
    render(<UsersAdminPage />);
    await screen.findByText(regularUser.email);

    fireEvent.change(screen.getByLabelText(`${regularUser.email} 的角色`), { target: { value: "admin" } });
    await waitFor(() => expect(state.updateUser).toHaveBeenCalledWith("token", regularUser.id, { role: "admin" }));
    expect(screen.getByText("用户角色已保存。")).toBeInTheDocument();
  });

  it("keeps reset password values until the confirmed request succeeds", async () => {
    state.resetUserPassword.mockRejectedValueOnce(new Error("重置失败"));
    render(<UsersAdminPage />);
    await screen.findByText(regularUser.email);
    fireEvent.click(screen.getByRole("button", { name: "重置密码" }));
    const dialog = screen.getByRole("dialog", { name: "重置密码对话框" });
    const password = within(dialog).getByLabelText("新密码");
    fireEvent.change(password, { target: { value: "new-passphrase-2026" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "重置" }));

    await screen.findByText("重置失败");
    expect(password).toHaveValue("new-passphrase-2026");
    expect(within(dialog).getByRole("button", { name: "重置" })).not.toBeDisabled();
  });

  it("enforces the 12 to 128 character policy before creating a user", async () => {
    render(<UsersAdminPage />);
    await screen.findByText(regularUser.email);
    fireEvent.click(screen.getByRole("button", { name: "创建用户" }));
    const dialog = screen.getByRole("dialog", { name: "创建用户对话框" });
    fireEvent.change(within(dialog).getByLabelText("邮箱"), {
      target: { value: "new@example.com" },
    });
    const password = within(dialog).getByLabelText("初始密码");
    const create = within(dialog).getByRole("button", { name: "创建" });

    expect(password).toHaveAttribute("minlength", "12");
    expect(password).toHaveAttribute("maxlength", "128");
    fireEvent.change(password, { target: { value: "x".repeat(11) } });
    expect(create).toBeDisabled();
    fireEvent.change(password, { target: { value: "x".repeat(12) } });
    expect(create).toBeEnabled();
    fireEvent.change(password, { target: { value: "x".repeat(129) } });
    expect(create).toBeDisabled();
  });

  it("saves a nullable per-user daily budget override", async () => {
    state.updateUserBudget.mockResolvedValue({ ...regularUser, daily_budget_override: 0 });
    render(<UsersAdminPage />);
    const row = await screen.findByRole("row", { name: new RegExp(regularUser.email) });
    fireEvent.change(within(row).getByLabelText(`${regularUser.email} 的日预算覆盖`), { target: { value: "0" } });
    fireEvent.click(within(row).getByRole("button", { name: "保存" }));

    await waitFor(() => expect(state.updateUserBudget).toHaveBeenCalledWith("token", regularUser.id, 0));
  });
});
