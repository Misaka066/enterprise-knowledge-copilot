import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { AssistantMessage } from "./assistant-message";
import { TaskMessage } from "./task-message";
import { WorkbenchInspector } from "./inspector";
import type { AgentRun, Message } from "@/lib/api/types";

const { session } = vi.hoisted(() => ({
  session: {
    token: "test-token",
    user: { id: "u-1", role: "user", is_demo: false },
  },
}));

vi.mock("@/components/app-session-provider", () => ({
  useAppSession: () => session,
}));

const sampleMessage: Message = {
  id: "msg-1",
  conversation_id: "conv-1",
  role: "assistant",
  message_kind: "chat",
  agent_run_id: null,
  content: "这是基于知识库的回答。",
  token_in: 120,
  token_out: 80,
  cost: 0.002,
  latency_ms: 2450,
  confidence: 0.9,
  verification_status: "supported",
  verification_reason: "supported",
  created_at: "2026-10-01T00:00:00Z",
  citations: [],
};

const sampleRun: AgentRun = {
  id: "run-1",
  knowledge_base_id: "kb-1",
  workspace_id: "ws-1",
  user_id: "u-1",
  source_conversation_id: "conv-1",
  execution_mode: "normal",
  simulated: false,
  routing_mode: "auto",
  routing_reason: "explicit",
  input: "查询工单状态",
  status: "completed",
  trace_id: "trace-1",
  result: { answer: "工单处理中" },
  error: null,
  total_duration_ms: 1800,
  steps: [
    { id: "s-1", sequence: 1, tool_name: "get_ticket", status: "completed", duration_ms: 900, arguments: { ticket_key: "IT-1" }, result: {}, error: null },
    { id: "s-2", sequence: 2, tool_name: "search_kb", status: "completed", duration_ms: 900, arguments: {}, result: {}, error: null },
  ],
  approvals: [],
  model_cost: 0.001,
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:02Z",
};

describe("普通成员不可读耗时及步数（管理员可见）", () => {
  it("普通成员在问答消息与任务消息中均看不到耗时、步数或执行链路入口", () => {
    render(
      <>
        <AssistantMessage message={sampleMessage} showAdminTrace={false} onCitation={vi.fn()} />
        <TaskMessage message={{ ...sampleMessage, message_kind: "task", agent_run_id: "run-1" }} run={sampleRun} showAdminMetrics={false} onOpen={vi.fn()} />
      </>,
    );

    expect(screen.queryByRole("button", { name: /执行链路/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/2\.45s/)).not.toBeInTheDocument();
    expect(screen.queryByText(/2 步/)).not.toBeInTheDocument();
    expect(screen.queryByText(/1\.80s/)).not.toBeInTheDocument();
  });

  it("管理员在问答消息与任务消息中可看到耗时、步数并打开执行链路", () => {
    const onOpenTrace = vi.fn();
    render(
      <>
        <AssistantMessage message={sampleMessage} showAdminTrace={true} onOpenTrace={onOpenTrace} onCitation={vi.fn()} />
        <TaskMessage message={{ ...sampleMessage, message_kind: "task", agent_run_id: "run-1" }} run={sampleRun} showAdminMetrics={true} onOpen={vi.fn()} />
      </>,
    );

    const traceBtn = screen.getByRole("button", { name: /执行链路/ });
    expect(traceBtn).toHaveTextContent("2.45s");
    fireEvent.click(traceBtn);
    expect(onOpenTrace).toHaveBeenCalledWith(sampleMessage);
    expect(screen.getByText("2 步")).toBeInTheDocument();
    expect(screen.getByText(/1\.80s/)).toBeInTheDocument();
  });

  it("非管理员在 WorkbenchInspector 中不渲染执行链路标签页", () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <WorkbenchInspector
          citation={null}
          runId={null}
          traceMessage={sampleMessage}
          showAdminTrace={false}
          open={true}
          activeTab="trace"
          onTabChange={vi.fn()}
          onClose={vi.fn()}
          token="test-token"
          onRunUpdated={vi.fn()}
        />
      </QueryClientProvider>,
    );

    expect(screen.queryByRole("button", { name: "执行链路" })).not.toBeInTheDocument();
  });
});
