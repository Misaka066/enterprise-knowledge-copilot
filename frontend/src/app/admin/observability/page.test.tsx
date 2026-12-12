import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import AdminObservabilityPage from "./page";
import {
  getObservabilitySummary,
  getObservabilityTraceDetail,
  listObservabilityTraces,
} from "@/lib/api/domains/observability";

const { session } = vi.hoisted(() => ({
  session: {
    status: "authenticated" as "authenticated" | "loading",
    token: "test-token",
    user: { id: "u-1", role: "admin", is_demo: false },
    workspaces: [{ id: "ws-1", name: "默认工作区" }],
  },
}));

vi.mock("@/components/app-session-provider", () => ({
  useAppSession: () => session,
}));

vi.mock("@/lib/api/domains/observability", () => ({
  getObservabilitySummary: vi.fn(),
  listObservabilityTraces: vi.fn(),
  getObservabilityTraceDetail: vi.fn(),
}));

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <AdminObservabilityPage />
    </QueryClientProvider>,
  );
}

describe("AdminObservabilityPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    session.status = "authenticated";
    session.user = { id: "u-1", role: "admin", is_demo: false };
    vi.mocked(getObservabilitySummary).mockResolvedValue({
      window_hours: 24,
      overview: {
        total_requests: 42,
        demo_requests: 3,
        chat_turns: 35,
        agent_runs: 7,
        failed_count: 2,
        degraded_count: 3,
        issue_rate: 0.119,
        avg_latency_ms: 1620,
        p50_latency_ms: 1400,
        p95_latency_ms: 3800,
        avg_ttft_ms: 410,
        failover_count: 2,
        failover_turns: 2,
        total_cost_usd: 0.0842,
      },
      stage_breakdown: [
        { name: "retrieval", label: "混合检索与重排", count: 35, avg_ms: 320, p95_ms: 680 },
        { name: "generation", label: "模型生成回答", count: 35, avg_ms: 1120, p95_ms: 2800 },
      ],
      tool_breakdown: [
        { tool_name: "get_ticket", calls: 7, succeeded: 7, failed: 0, success_rate: 1, avg_ms: 210, p95_ms: 380 },
      ],
      model_breakdown: [
        { provider: "openai", model: "gpt-4o-mini", calls: 40, errors: 1, avg_ms: 950, p95_ms: 2100, token_in: 12000, token_out: 3000, cost: 0.05 },
      ],
      provider_routes: [
        {
          provider: "openai",
          model: "gpt-4o-mini",
          capability: "llm",
          purpose: "generation",
          route_hash: "r-1",
          metadata_state: "ok",
          metadata_checked_at: null,
          circuit: { state: "open", retry_after_seconds: 25, recent_retryable_failures: 3, backend: "memory" },
        },
      ],
    });
    vi.mocked(listObservabilityTraces).mockResolvedValue({
      total: 42,
      items: [
        {
          id: "msg-1",
          kind: "chat",
          is_demo: true,
          created_at: "2026-10-01T10:00:00Z",
          workspace_id: "ws-1",
          workspace_name: "默认工作区",
          user_email: "alice@example.com",
          summary: "VPN 连接失败怎么排查",
          status: "completed",
          latency_ms: 1850,
          ttft_ms: 410,
          step_count: 3,
          tools: [],
          models: ["openai/gpt-4o-mini"],
          failover_count: 1,
          token_in: 400,
          token_out: 150,
          cost_usd: 0.002,
          has_trace: true,
        },
      ],
    });
    vi.mocked(getObservabilityTraceDetail).mockResolvedValue({
      kind: "chat",
      is_demo: true,
      id: "msg-1",
      conversation_id: "conv-1",
      created_at: "2026-10-01T10:00:00Z",
      user_email: "alice@example.com",
      status: "completed",
      latency_ms: 1850,
      token_in: 400,
      token_out: 150,
      cost_usd: 0.002,
      verification_status: "supported",
      verification_reason: "supported",
      trace: {
        trace_version: 1,
        route: "simple",
        path: "rag",
        question: { planned: "VPN 连接失败怎么排查", resolution: "direct" },
        retrieval: [],
        context: { packed: [], dropped: [] },
        verification: {
          status: "supported",
          reason: "supported",
          coverage: "complete",
          mode: "llm_batch",
          degraded_reason: null,
          claims_total: 1,
          claims_supported: 1,
          claims: [],
          removed_claim_sha256: [],
          cited_chunk_ids: [],
        },
        calls: { model_calls: 1, call_limit: 4, by_purpose: { generation: 1 }, corrections: 0 },
        total_latency_ms: 1850,
        ttft_ms: 410,
        stages: [{ name: "generation", label: "模型生成回答", start_ms: 0, duration_ms: 1850, status: "ok" }],
        invocations: [],
        failover_count: 1,
        failover_events: [],
      },
    });
  });

  it.each([
    { role: "user", is_demo: false },
    { role: "admin", is_demo: true },
  ])("blocks unauthorized users without calling admin endpoints ($role, demo=$is_demo)", (user) => {
    session.user = { id: "u-2", ...user };
    renderPage();
    expect(screen.getByText("需要平台管理员权限")).toBeInTheDocument();
    expect(getObservabilitySummary).not.toHaveBeenCalled();
    expect(listObservabilityTraces).not.toHaveBeenCalled();
  });

  it("updates both queries and resets pagination when the traffic scope changes", async () => {
    renderPage();
    const scope = screen.getByRole("combobox", { name: "流量范围" });
    expect(scope).toHaveDisplayValue("全部流量");
    const expectScope = (trafficScope: string, offset: number) => {
      expect(getObservabilitySummary).toHaveBeenLastCalledWith(
        "test-token", expect.objectContaining({ trafficScope }), expect.any(AbortSignal),
      );
      expect(listObservabilityTraces).toHaveBeenLastCalledWith(
        "test-token", expect.objectContaining({ trafficScope, offset }), expect.any(AbortSignal),
      );
    };
    expectScope("all", 0);
    fireEvent.click(await screen.findByRole("button", { name: "下一页" }));
    await waitFor(() => expectScope("all", 20));
    fireEvent.change(scope, { target: { value: "demo" } });
    expect(scope).toHaveDisplayValue("仅临时演示");
    await waitFor(() => expectScope("demo", 0));
    fireEvent.change(scope, { target: { value: "standard" } });
    expect(scope).toHaveDisplayValue("仅正式账号");
    await waitFor(() => expectScope("standard", 0));
  });

  it("renders summary KPIs, circuit breaker alert, trace list, and opens detail drawer", async () => {
    renderPage();
    expect(await screen.findByText("42")).toBeInTheDocument();
    expect(screen.getByText(/含临时演示 3/)).toBeInTheDocument();
    expect(screen.getByText(/检测到 1 条供应商路由处于熔断或半开状态/)).toBeInTheDocument();
    expect(screen.getByText("VPN 连接失败怎么排查")).toBeInTheDocument();
    expect(within(screen.getByRole("table")).getByText("演示")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "查看链路" }));
    await waitFor(() => expect(getObservabilityTraceDetail).toHaveBeenCalledWith("test-token", "chat", "msg-1", expect.any(AbortSignal)));
    expect(await screen.findByText("问答执行链路瀑布图")).toBeInTheDocument();
    expect(await within(screen.getByRole("dialog")).findByText("演示")).toBeInTheDocument();
  });

  it("uses semantic badge variants for processing, awaiting_approval, and denied states including agent drawer", async () => {
    vi.mocked(listObservabilityTraces).mockResolvedValue({
      total: 3,
      items: [
        {
          id: "run-1",
          kind: "agent",
          is_demo: false,
          created_at: "2026-10-01T10:00:00Z",
          workspace_id: "ws-1",
          workspace_name: "默认工作区",
          user_email: "bob@example.com",
          summary: "查询工单状态",
          status: "processing",
          latency_ms: 400,
          ttft_ms: null,
          step_count: 1,
          tools: ["get_ticket"],
          models: [],
          failover_count: 0,
          token_in: 0,
          token_out: 0,
          cost_usd: null,
          reserved_cost_usd: 0.01,
          has_trace: true,
        },
        {
          id: "run-2",
          kind: "agent",
          is_demo: false,
          created_at: "2026-10-01T09:59:00Z",
          workspace_id: "ws-1",
          workspace_name: "默认工作区",
          user_email: "bob@example.com",
          summary: "更新工单",
          status: "awaiting_approval",
          latency_ms: 300,
          ttft_ms: null,
          step_count: 1,
          tools: ["update_ticket"],
          models: [],
          failover_count: 0,
          token_in: 0,
          token_out: 0,
          cost_usd: null,
          reserved_cost_usd: 0,
          has_trace: true,
        },
        {
          id: "run-3",
          kind: "agent",
          is_demo: false,
          created_at: "2026-10-01T09:58:00Z",
          workspace_id: "ws-1",
          workspace_name: "默认工作区",
          user_email: "bob@example.com",
          summary: "非法操作",
          status: "denied",
          latency_ms: 200,
          ttft_ms: null,
          step_count: 0,
          tools: [],
          models: [],
          failover_count: 0,
          token_in: 0,
          token_out: 0,
          cost_usd: null,
          reserved_cost_usd: 0,
          has_trace: true,
        },
      ],
    });
    vi.mocked(getObservabilityTraceDetail).mockResolvedValue({
      kind: "agent",
      is_demo: false,
      id: "run-1",
      trace_id: "trace-1",
      created_at: "2026-10-01T10:00:00Z",
      user_email: "bob@example.com",
      status: "processing",
      raw_status: "running",
      cost_usd: null,
      reserved_cost_usd: 0.01,
      input: "查询工单状态",
      error: null,
      total_duration_ms: 400,
      steps: [],
    });

    renderPage();
    const table = await screen.findByRole("table");
    expect(within(table).getByText("处理中").parentElement?.className).toContain("bg-sky-50");
    expect(within(table).getByText("待审批").parentElement?.className).toContain("bg-amber-50");
    expect(within(table).getByText("已拒绝").parentElement?.className).toContain("bg-red-50");

    fireEvent.click(within(table).getAllByRole("button", { name: "查看链路" })[0]);
    const dialog = await screen.findByRole("dialog");
    const drawerBadge = await within(dialog).findByText("正在执行");
    expect(drawerBadge.parentElement?.className).toContain("bg-sky-50");
  });
});
