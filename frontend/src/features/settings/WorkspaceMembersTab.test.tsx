import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { WorkspaceMembersTab } from "./WorkspaceMembersTab";

const api = vi.hoisted(() => ({
  listWorkspaceMembers: vi.fn(),
}));

vi.mock("@/components/app-session-provider", () => ({
  useAppSession: () => ({ refreshWorkspaces: vi.fn() }),
}));
vi.mock("@/lib/api/domains/workspaces", () => ({
  listWorkspaceMembers: api.listWorkspaceMembers,
  removeWorkspaceMember: vi.fn(),
  transferWorkspaceOwnership: vi.fn(),
  upsertWorkspaceMember: vi.fn(),
}));

const members = [
  { user_id: "owner", email: "owner@example.com", display_name: "Owner", role: "owner" as const },
  { user_id: "member", email: "member@example.com", display_name: "Member", role: "member" as const },
];

function renderTab(
  workspaceType: "personal" | "team",
  currentUserId = "owner",
  workspaceRole: "owner" | "platform_admin" = "owner",
) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <WorkspaceMembersTab
        token="token"
        workspaceId="workspace"
        currentUserId={currentUserId}
        workspaceRole={workspaceRole}
        workspaceType={workspaceType}
        onError={vi.fn()}
        onNotice={vi.fn()}
      />
    </QueryClientProvider>,
  );
}

describe("WorkspaceMembersTab", () => {
  beforeEach(() => {
    api.listWorkspaceMembers.mockResolvedValue(members);
  });

  it("does not offer ownership transfer for a personal workspace", async () => {
    renderTab("personal");

    await screen.findByText("member@example.com");
    expect(screen.queryByRole("button", { name: "转为所有者" })).not.toBeInTheDocument();
  });

  it("keeps ownership transfer available for a team workspace", async () => {
    renderTab("team");

    expect(await screen.findByRole("button", { name: "转为所有者" })).toBeEnabled();
  });

  it("lets a platform admin recover ownership for themselves", async () => {
    renderTab("team", "member", "platform_admin");

    expect(await screen.findByRole("button", { name: "转为所有者" })).toBeEnabled();
  });
});
