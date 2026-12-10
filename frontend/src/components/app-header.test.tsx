import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { OverlayProvider } from "@/components/ui/dropdown-menu";
import QueryProvider from "@/components/query-provider";

const session = vi.hoisted(() => ({
  status: "authenticated",
  token: "token",
  user: { id: "user", email: "owner@example.com", display_name: "Owner", role: "user" },
  workspaces: [
    { id: "workspace-a", name: "工作区 A", current_user_role: "owner" },
    { id: "workspace-b", name: "工作区 B", current_user_role: "member" },
  ],
  currentWorkspaceId: "workspace-a",
  setCurrentWorkspaceId: vi.fn(),
  refreshWorkspaces: vi.fn(),
  logout: vi.fn(),
}));

vi.mock("next/link", () => ({
  default: ({ children, ...props }: React.AnchorHTMLAttributes<HTMLAnchorElement>) => <a {...props}>{children}</a>,
}));
vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useRouter: () => ({ push: vi.fn() }),
}));
vi.mock("@/components/app-session-provider", () => ({ useAppSession: () => session }));
vi.mock("@/components/unsaved-changes-provider", () => ({
  useUnsavedChanges: () => ({ confirmNavigation: () => false }),
}));

import AppHeader from "./app-header";

describe("AppHeader", () => {
  it("opens the workspace creation dialog without blocking on a retained draft", () => {
    session.user = { id: "user", email: "owner@example.com", display_name: "Owner", role: "user" };
    render(
      <QueryProvider>
        <OverlayProvider>
          <AppHeader />
        </OverlayProvider>
      </QueryProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "新建工作区" }));

    const dialogs = document.querySelectorAll<HTMLDialogElement>("dialog[open]");
    expect(dialogs).toHaveLength(1);
    expect(within(dialogs[0]).getByLabelText("工作区名称")).toBeInTheDocument();
  });

  it("does not expose the desktop collapse control inside the mobile navigation Drawer", () => {
    session.user = { id: "user", email: "owner@example.com", display_name: "Owner", role: "user" };
    render(
      <QueryProvider>
        <OverlayProvider>
          <AppHeader />
        </OverlayProvider>
      </QueryProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "打开菜单" }));

    const drawer = screen.getByRole("dialog", { name: "Enterprise Knowledge" });
    expect(within(drawer).queryByRole("button", { name: "收起侧栏" })).not.toBeInTheDocument();
  });

  it("expands the collapsed sidebar before switching workspaces", () => {
    session.user = { id: "user", email: "owner@example.com", display_name: "Owner", role: "user" };
    const onCollapsedChange = vi.fn();
    render(
      <QueryProvider>
        <OverlayProvider>
          <AppHeader collapsed onCollapsedChange={onCollapsedChange} />
        </OverlayProvider>
      </QueryProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "展开侧栏以切换工作区" }));

    expect(onCollapsedChange).toHaveBeenCalledWith(false);
  });

  it("shows the audit log entry to platform admins", () => {
    session.user = { id: "admin", email: "admin@example.com", display_name: "Admin", role: "admin" };
    render(
      <QueryProvider>
        <OverlayProvider>
          <AppHeader />
        </OverlayProvider>
      </QueryProvider>,
    );

    expect(screen.getByRole("link", { name: /审计日志/ })).toHaveAttribute("href", "/admin/audit");
  });

  it("keeps sidebar conversation search collapsed until expanded", () => {
    session.user = { id: "admin", email: "admin@example.com", display_name: "Admin", role: "admin" };
    render(
      <QueryProvider>
        <OverlayProvider>
          <AppHeader />
        </OverlayProvider>
      </QueryProvider>,
    );

    expect(screen.queryByLabelText("搜索会话")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "展开搜索" }));
    expect(screen.getByLabelText("搜索会话")).toBeInTheDocument();
  });
});
