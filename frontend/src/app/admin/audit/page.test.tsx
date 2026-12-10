import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  session: {
    status: "authenticated",
    token: "token",
    user: { id: "admin", role: "admin", is_demo: false },
  } as any,
  listAuditLogs: vi.fn(),
}));

vi.mock("@/components/app-session-provider", () => ({ useAppSession: () => state.session }));
vi.mock("@/lib/api/domains/audit", () => ({ listAuditLogs: state.listAuditLogs }));

import AuditAdminPage from "./page";

describe("AuditAdminPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.session.status = "authenticated";
    state.session.token = "token";
    state.session.user = { id: "admin", role: "admin", is_demo: false };
    state.listAuditLogs.mockResolvedValue([
      {
        id: "audit-1",
        actor_id: "actor-12345678",
        action: "agent.approval_approved",
        resource_type: "agent_run",
        resource_id: "run-12345678",
        metadata: { approval_id: "approval-1" },
        created_at: "2026-08-13T00:00:00Z",
      },
    ]);
  });

  it("loads recent audit records for admins", async () => {
    render(<AuditAdminPage />);

    expect(await screen.findByText("agent.approval_approved")).toBeInTheDocument();
    expect(state.listAuditLogs).toHaveBeenCalledWith("token");
  });

  it("shows a narrow 403 for non-admin users", () => {
    state.session.user = { id: "user", role: "user", is_demo: false };
    render(<AuditAdminPage />);

    expect(screen.getByText(/403 权限不足/)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "审计日志" })).not.toBeInTheDocument();
    expect(state.listAuditLogs).not.toHaveBeenCalled();
  });

  it("filters, paginates, and opens the JSON detail drawer when clicking a row", async () => {
    const logs = Array.from({ length: 30 }, (_, index) => ({
      id: `audit-${index + 1}`,
      actor_id: `actor-${index + 1}`,
      action: index === 0 ? "admin_settings.update" : `document.ingest_${index + 1}`,
      resource_type: index === 0 ? "settings" : "document",
      resource_id: `res-${index + 1}`,
      metadata: { seq: index + 1 },
      created_at: "2026-08-13T00:00:00Z",
    }));
    state.listAuditLogs.mockResolvedValue(logs);

    render(<AuditAdminPage />);

    expect(await screen.findByText("admin_settings.update")).toBeInTheDocument();
    expect(screen.queryByText("document.ingest_26")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(await screen.findByText("document.ingest_26")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("动作分类"), { target: { value: "config" } });
    expect(screen.getByText("admin_settings.update")).toBeInTheDocument();
    expect(screen.queryByText("document.ingest_26")).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("admin_settings.update"));
    const drawer = screen.getByRole("dialog", { name: "审计事件详情" });
    expect(within(drawer).getByText(/"seq": 1/)).toBeInTheDocument();
  });
});
