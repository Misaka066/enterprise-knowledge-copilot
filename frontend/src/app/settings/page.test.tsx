import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  session: {
    status: "authenticated",
    token: "token",
    user: { id: "user", email: "user@example.com", display_name: "User", role: "user", is_active: true, is_demo: false },
    preferences: { always_show_handling: false, expires_at: null },
    refreshPreferences: vi.fn(),
  } as any,
  updateUserPreferences: vi.fn(),
}));

vi.mock("@/components/app-session-provider", () => ({ useAppSession: () => state.session }));
vi.mock("@/lib/api/domains/preferences", () => ({ updateUserPreferences: state.updateUserPreferences }));

import SettingsPage from "./page";

describe("SettingsPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.session.status = "authenticated";
    state.session.token = "token";
    state.session.user = { id: "user", email: "user@example.com", display_name: "User", role: "user", is_active: true, is_demo: false };
    state.session.preferences = { always_show_handling: false, expires_at: null };
    state.updateUserPreferences.mockResolvedValue({ always_show_handling: true, expires_at: null });
  });

  it("persists the personal handling preference without exposing platform settings", async () => {
    render(<SettingsPage />);
    const toggle = screen.getByRole("switch", { name: "始终显示处理方式选择器" });
    expect(toggle).not.toBeChecked();

    fireEvent.click(toggle);

    await waitFor(() => expect(state.updateUserPreferences).toHaveBeenCalledWith("token", { always_show_handling: true }));
    expect(state.session.refreshPreferences).toHaveBeenCalledOnce();
    expect(screen.queryByText("模型连接")).not.toBeInTheDocument();
  });

  it("shows the temporary lifetime for a demo preference", () => {
    state.session.user = {
      ...state.session.user,
      is_demo: true,
      demo_session_expires_at: new Date(Date.now() + 90 * 60_000).toISOString(),
    };
    render(<SettingsPage />);

    expect(screen.getByText(/演示会话剩余/)).toBeInTheDocument();
    expect(screen.getByText(/偏好会随本次演示会话自动删除/)).toBeInTheDocument();
  });

  it("requires authentication before changing personal preferences", () => {
    state.session.status = "anonymous";
    state.session.token = null;
    state.session.user = null;
    render(<SettingsPage />);

    expect(screen.getByText("登录后才能修改个人偏好。")).toBeInTheDocument();
    expect(state.updateUserPreferences).not.toHaveBeenCalled();
  });
});
