import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkbenchInspector } from "./inspector";

const api = vi.hoisted(() => ({
  getAgentRun: vi.fn(),
  decideAgentApproval: vi.fn(),
  session: {
    status: "authenticated",
    token: "token",
    user: { id: "reviewer-1", role: "user" } as { id: string; role: string; is_demo?: boolean },
  },
}));

vi.mock("@/lib/api/domains/agent-runs", () => ({
  getAgentRun: api.getAgentRun,
  decideAgentApproval: api.decideAgentApproval,
}));

vi.mock("@/components/app-session-provider", () => ({
  useAppSession: () => api.session,
}));

const citation = {
  chunk_id: "chunk-1",
  source_available: true,
  chunk_seq: 1,
  document_id: "document-1",
  filename: "VPN 手册.pdf",
  version_no: 1,
  source_ref: "第 4 节",
  score: 0.92,
  rerank_score: 0.9,
  snippet: "高优先级 VPN 故障在 15 分钟内响应。",
  page: 4,
  heading_path: "服务级别",
  knowledge_base_id: "kb-1",
  knowledge_base_name: "VPN 知识库",
};

const originalMatchMedia = window.matchMedia;

afterEach(() => {
  Object.defineProperty(window, "matchMedia", { configurable: true, value: originalMatchMedia });
});

beforeEach(() => {
  vi.clearAllMocks();
  api.session.user = { id: "reviewer-1", role: "user" };
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: vi.fn().mockImplementation(() => ({
      matches: true,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })),
  });
});

function QueryWrapper({ children }: { children: ReactNode }) {
  const [queryClient] = useState(() => new QueryClient({ defaultOptions: { queries: { retry: false } } }));
  return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
}

function renderInspector(runId = "run-1") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <WorkbenchInspector
        citation={null}
        runId={runId}
        activeTab="agent"
        onTabChange={vi.fn()}
        onClose={vi.fn()}
        token="token"
        onRunUpdated={vi.fn()}
      />
    </QueryClientProvider>,
  );
}

const pendingRun = {
  id: "run-1",
  knowledge_base_id: "kb-1",
  workspace_id: "workspace-1",
  user_id: "requester-1",
  source_conversation_id: null,
  execution_mode: "normal",
  simulated: false,
  routing_mode: "task",
  routing_reason: "test",
  input: "创建 VPN 工单",
  status: "awaiting_approval",
  trace_id: "trace-1",
  result: {},
  error: null,
  model_cost: 0,
  created_at: "2026-08-13T00:00:00Z",
  updated_at: "2026-08-13T00:00:00Z",
  steps: [
    {
      id: "step-0",
      sequence: 1,
      tool_name: "search_knowledge",
      status: "completed",
      arguments: { query: "VPN 无法连接", top_k: 5 },
      result: {},
      error: null,
    },
    {
      id: "step-1",
      sequence: 2,
      tool_name: "create_ticket",
      status: "planned",
      arguments: {
        summary: "VPN 客户端无法建立隧道",
        description: "用户反馈 VPN 连接失败，已重启客户端。\n联系方式：***",
        priority: "high",
      },
      result: {},
      error: null,
    },
  ],
  approvals: [{
    id: "approval-1",
    agent_step_id: "step-1",
    requester_id: "requester-1",
    approver_id: "reviewer-1",
    self_approval: false,
    expires_at: null,
    status: "pending",
    decided_by: null,
    decided_at: null,
    created_at: "2026-08-13T00:00:00Z",
  }],
};

describe("WorkbenchInspector", () => {
  it("uses the side inspector without mounting a mobile Drawer on desktop", async () => {
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: vi.fn().mockImplementation(() => ({
        matches: true,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    });

    render(
      <WorkbenchInspector
        citation={citation}
        runId={null}
        activeTab="citation"
        onTabChange={vi.fn()}
        onClose={vi.fn()}
        token="token"
        onRunUpdated={vi.fn()}
      />,
      { wrapper: QueryWrapper },
    );

    await waitFor(() => expect(screen.getByRole("complementary", { name: "详情" })).toBeInTheDocument());
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "来源详情" })).not.toBeInTheDocument());
  });

  it("keeps the selected context outside the component while the inspector is closed", async () => {
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: vi.fn().mockImplementation(() => ({
        matches: true,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    });

    const props = {
      citation,
      runId: null,
      activeTab: "citation" as const,
      onTabChange: vi.fn(),
      onClose: vi.fn(),
      token: "token",
      onRunUpdated: vi.fn(),
    };
    const { rerender } = render(<WorkbenchInspector {...props} open={false} />, { wrapper: QueryWrapper });

    expect(screen.queryByRole("complementary", { name: "详情" })).not.toBeInTheDocument();
    rerender(<WorkbenchInspector {...props} open />);
    await waitFor(() => expect(screen.getByRole("complementary", { name: "详情" })).toBeInTheDocument());
  });

  it("shows approval actions only to the assigned reviewer", async () => {
    api.getAgentRun.mockResolvedValue(pendingRun);
    renderInspector();

    expect(await screen.findByText("批准待执行操作")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "批准" })).toBeInTheDocument();

    api.session.user = { id: "other-user", role: "user" };
    api.getAgentRun.mockResolvedValue({ ...pendingRun, id: "run-2" });
    renderInspector("run-2");

    expect(await screen.findByText("当前账号不能处理该审批。")).toBeInTheDocument();
    expect(screen.queryAllByRole("button", { name: "批准" })).toHaveLength(1);
  });

  it("shows the pending step's write arguments instead of only the user input", async () => {
    api.getAgentRun.mockResolvedValue(pendingRun);
    renderInspector();

    const detail = await screen.findByLabelText("待执行内容");
    expect(detail).toHaveTextContent("第 2 步 · 创建工单");
    expect(detail).toHaveTextContent("创建工单");
    expect(detail).toHaveTextContent("VPN 客户端无法建立隧道");
    expect(detail).toHaveTextContent("用户反馈 VPN 连接失败，已重启客户端。");
    expect(detail).toHaveTextContent("联系方式：***");
    expect(detail).toHaveTextContent("高");
    expect(detail).not.toHaveTextContent("VPN 无法连接");
    expect(screen.getAllByText("当前审批")).toHaveLength(1);
    expect(screen.getByText("2. 创建工单").closest("li")).toHaveTextContent("当前审批");
    expect(screen.getByText("1. 检索知识库").closest("li")).not.toHaveTextContent("当前审批");
    expect(screen.getByRole("button", { name: "批准" })).toBeEnabled();
  });

  it("describes ticket updates by target and change", async () => {
    api.getAgentRun.mockResolvedValue({
      ...pendingRun,
      id: "run-update",
      input: "把 IT-42 标记为已解决",
      steps: [{
        id: "step-1",
        sequence: 1,
        tool_name: "update_ticket",
        status: "planned",
        arguments: { ticket_key: "IT-42", status: "resolved", comment: "已更换证书后恢复" },
        result: {},
        error: null,
      }],
    });
    renderInspector("run-update");

    const detail = await screen.findByLabelText("待执行内容");
    expect(detail).toHaveTextContent("更新工单");
    expect(detail).toHaveTextContent("IT-42");
    expect(detail).toHaveTextContent("已解决");
    expect(detail).toHaveTextContent("已更换证书后恢复");
  });

  it("blocks approval when the pending step cannot be located", async () => {
    api.getAgentRun.mockResolvedValue({
      ...pendingRun,
      id: "run-missing",
      approvals: [{ ...pendingRun.approvals[0], agent_step_id: "step-unknown" }],
    });
    renderInspector("run-missing");

    expect(await screen.findByText("批准待执行操作")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("无法定位本次审批对应的执行步骤");
    expect(screen.queryByLabelText("待执行内容")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "批准" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "拒绝" })).toBeEnabled();
  });

  it("renders approval failures in the panel instead of only logging them", async () => {
    api.getAgentRun.mockResolvedValue(pendingRun);
    api.decideAgentApproval.mockRejectedValue(new Error("Approval forbidden"));
    renderInspector();
    await screen.findByText("批准待执行操作");

    fireEvent.click(screen.getByRole("button", { name: "批准" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("你无权处理该审批。");
  });

  it("tells a Demo requester that an administrator is reviewing the simulation", async () => {
    api.session.user = { id: "demo-requester", role: "user", is_demo: true };
    api.getAgentRun.mockResolvedValue({
      ...pendingRun,
      id: "demo-run",
      user_id: "demo-requester",
      execution_mode: "simulated",
      simulated: true,
      approvals: [{
        ...pendingRun.approvals[0],
        requester_id: "demo-requester",
        approver_id: "platform-admin",
      }],
    });

    renderInspector("demo-run");

    expect(await screen.findByText("已提交平台管理员审批，请等待处理。")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "批准" })).not.toBeInTheDocument();
  });

  it("lets the reader switch between multiple citations inside the inspector", () => {
    const secondCitation = {
      ...citation,
      chunk_id: "chunk-2",
      document_id: "document-2",
      filename: "运维排障手册.pdf",
      snippet: "连接超时时先核对证书有效期。",
    };
    const onSelectCitation = vi.fn();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <WorkbenchInspector
          citation={citation}
          citations={[citation, secondCitation]}
          onSelectCitation={onSelectCitation}
          runId={null}
          activeTab="citation"
          onTabChange={vi.fn()}
          onClose={vi.fn()}
          token="token"
          onRunUpdated={vi.fn()}
        />
      </QueryClientProvider>,
    );

    const switcher = screen.getByRole("navigation", { name: "来源切换" });
    expect(switcher).toHaveTextContent("[1]");
    expect(switcher).toHaveTextContent("[2]");
    expect(screen.getByRole("button", { name: /\[1\].*VPN 手册\.pdf/ })).toHaveAttribute("aria-current", "true");

    fireEvent.click(screen.getByRole("button", { name: /\[2\].*运维排障手册\.pdf/ }));
    expect(onSelectCitation).toHaveBeenCalledWith(secondCitation);

    expect(screen.getByText("第 1 / 2 处引用")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "上一处引用" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "下一处引用" }));
    expect(onSelectCitation).toHaveBeenLastCalledWith(secondCitation);

    onSelectCitation.mockClear();
    fireEvent.keyDown(window, { key: "ArrowRight" });
    expect(onSelectCitation).toHaveBeenCalledWith(secondCitation);
  });

  it("renders only one close button inside the mobile Drawer without duplicate headers", async () => {
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: vi.fn().mockImplementation(() => ({
        matches: false,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    });

    render(
      <WorkbenchInspector
        citation={citation}
        runId={null}
        activeTab="citation"
        onTabChange={vi.fn()}
        onClose={vi.fn()}
        token="token"
        onRunUpdated={vi.fn()}
      />,
      { wrapper: QueryWrapper },
    );

    const drawer = await screen.findByRole("dialog", { name: "来源详情" });
    expect(drawer.querySelectorAll('button[aria-label*="关闭"]')).toHaveLength(1);
  });
});
