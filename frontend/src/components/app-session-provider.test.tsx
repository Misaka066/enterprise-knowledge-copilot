import { act, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import QueryProvider from "./query-provider";
import { AppSessionProvider, useAppSession } from "./app-session-provider";
import {
  AUTH_EXPIRED_EVENT,
  COOKIE_SESSION_TOKEN,
  clearStoredToken,
  getStoredToken,
  setStoredToken,
} from "@/lib/api/transport";
import { getCurrentUser, getCurrentUserBudget, logout } from "@/lib/api/domains/auth";
import { getUserPreferences } from "@/lib/api/domains/preferences";
import { listWorkspaces } from "@/lib/api/domains/workspaces";
import {
  settingsDraftKey,
  writeSettingsDraft,
} from "@/features/settings/settings-draft-storage";

const navigation = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn(), refresh: vi.fn() }));

vi.mock("next/navigation", () => ({
  usePathname: () => "/settings",
  useRouter: () => navigation,
}));

vi.mock("@/lib/api/domains/auth", () => ({
  getCurrentUser: vi.fn(),
  getCurrentUserBudget: vi.fn(),
  logout: vi.fn(),
}));
vi.mock("@/lib/api/domains/preferences", () => ({ getUserPreferences: vi.fn() }));
vi.mock("@/lib/api/domains/workspaces", () => ({ listWorkspaces: vi.fn() }));

function Probe() {
  const session = useAppSession();
  return (
    <div>
      <span data-testid="status">{session.status}</span>
      <span data-testid="user">{session.user?.email ?? "none"}</span>
      <span data-testid="workspace-count">{session.workspaces.length}</span>
      <span data-testid="current-workspace">{session.currentWorkspaceId || "none"}</span>
      <span data-testid="error">{session.error || "none"}</span>
      <button type="button" onClick={() => session.setCurrentWorkspaceId("workspace-2")}>切换工作区</button>
      <button type="button" onClick={() => void session.refreshSession()}>刷新会话</button>
      <button type="button" onClick={() => void session.logout()}>退出登录</button>
    </div>
  );
}

function renderSession() {
  return render(
    <QueryProvider>
      <AppSessionProvider>
        <Probe />
      </AppSessionProvider>
    </QueryProvider>,
  );
}

describe("AppSessionProvider", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    clearStoredToken();
    window.localStorage.clear();
    window.sessionStorage.clear();
    vi.mocked(getCurrentUser).mockResolvedValue({
      id: "user",
      email: "user@example.com",
      display_name: "User",
      role: "user",
      is_active: true,
    });
    vi.mocked(getCurrentUserBudget).mockResolvedValue({
      budget_date: "2026-07-23",
      limit: 5,
      spent: 0,
      reserved: 0,
      carry_in_debt: 0,
      remaining: 5,
      ratio: 0,
      state: "available",
      reset_at: "2026-07-24T00:00:00Z",
    });
    vi.mocked(getUserPreferences).mockResolvedValue({ always_show_handling: false, expires_at: null });
    vi.mocked(logout).mockResolvedValue({ ok: true });
    vi.mocked(listWorkspaces).mockResolvedValue([
      {
        id: "workspace",
        name: "Workspace",
        owner_id: "user",
        workspace_type: "team",
        created_at: "2026-07-15T00:00:00Z",
        current_user_role: "owner",
      },
    ]);
  });

  it("loads user and workspace state through stable session query keys", async () => {
    setStoredToken("token");
    renderSession();

    await waitFor(() => expect(screen.getByTestId("status")).toHaveTextContent("authenticated"));
    expect(screen.getByTestId("user")).toHaveTextContent("user@example.com");
    expect(screen.getByTestId("workspace-count")).toHaveTextContent("1");
    expect(screen.getByTestId("current-workspace")).toHaveTextContent("workspace");
    expect(getCurrentUser).toHaveBeenCalledWith(COOKIE_SESSION_TOKEN);
    expect(listWorkspaces).toHaveBeenCalledWith(COOKIE_SESSION_TOKEN);
  });

  it("persists and restores the current workspace per user", async () => {
    vi.mocked(listWorkspaces).mockResolvedValue([
      {
        id: "workspace",
        name: "Workspace",
        owner_id: "user",
        workspace_type: "team",
        created_at: "2026-07-15T00:00:00Z",
        current_user_role: "owner",
      },
      {
        id: "workspace-2",
        name: "Workspace 2",
        owner_id: "user",
        workspace_type: "team",
        created_at: "2026-07-15T00:00:00Z",
        current_user_role: "member",
      },
    ]);
    setStoredToken("token");
    renderSession();
    await waitFor(() => expect(screen.getByTestId("current-workspace")).toHaveTextContent("workspace"));

    act(() => screen.getByRole("button", { name: "切换工作区" }).click());

    expect(screen.getByTestId("current-workspace")).toHaveTextContent("workspace-2");
    expect(window.localStorage.getItem("ekc.current-workspace:user")).toBe("workspace-2");
  });

  it("clears cached session data and redirects when auth expires", async () => {
    setStoredToken("token");
    renderSession();
    await waitFor(() => expect(screen.getByTestId("status")).toHaveTextContent("authenticated"));

    act(() => window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT)));

    expect(screen.getByTestId("status")).toHaveTextContent("expired");
    expect(screen.getByTestId("user")).toHaveTextContent("none");
    expect(navigation.replace).toHaveBeenCalledWith(expect.stringContaining("/login?next="));
  });

  it("keeps an authenticated user when the workspace query temporarily fails", async () => {
    setStoredToken("token");
    renderSession();
    await waitFor(() => expect(screen.getByTestId("status")).toHaveTextContent("authenticated"));
    vi.mocked(listWorkspaces).mockRejectedValueOnce(new Error("workspace unavailable"));
    await act(async () => { screen.getByRole("button", { name: "刷新会话" }).click(); });
    await waitFor(() => expect(screen.getByTestId("status")).toHaveTextContent("authenticated"));
    expect(getStoredToken()).toBe(COOKIE_SESSION_TOKEN);
  });

  it("reports an unavailable service instead of treating a failed cookie probe as anonymous", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new TypeError("network unavailable"));
    renderSession();

    await waitFor(() => expect(screen.getByTestId("status")).toHaveTextContent("unavailable"));
    expect(screen.getByTestId("error")).toHaveTextContent("暂时无法连接服务");
    expect(navigation.replace).not.toHaveBeenCalled();
  });

  it("clears the current user's session drafts on explicit logout", async () => {
    setStoredToken("token");
    const draftKey = settingsDraftKey("user", "workspace", "workspace-policy");
    writeSettingsDraft(draftKey, { value: "server" }, { value: "local" });
    renderSession();
    await waitFor(() => expect(screen.getByTestId("status")).toHaveTextContent("authenticated"));

    await act(async () => { screen.getByRole("button", { name: "退出登录" }).click(); });

    expect(logout).toHaveBeenCalledOnce();
    expect(window.sessionStorage.getItem(draftKey)).toBeNull();
    expect(getStoredToken()).toBe("");
    expect(navigation.push).toHaveBeenCalledWith("/login");
  });

  it("keeps the cookie session when server logout fails", async () => {
    setStoredToken("token");
    vi.mocked(logout).mockRejectedValueOnce(new Error("退出接口不可用"));
    renderSession();
    await waitFor(() => expect(screen.getByTestId("status")).toHaveTextContent("authenticated"));

    await act(async () => { screen.getByRole("button", { name: "退出登录" }).click(); });

    expect(getStoredToken()).toBe(COOKIE_SESSION_TOKEN);
    expect(screen.getByTestId("error")).toHaveTextContent("退出接口不可用");
    expect(navigation.push).not.toHaveBeenCalled();
  });
});
