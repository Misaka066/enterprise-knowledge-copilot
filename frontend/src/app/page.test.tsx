import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import QueryProvider from "@/components/query-provider";
import { OverlayProvider } from "@/components/ui/dropdown-menu";

const api = vi.hoisted(() => ({
  listKnowledgeBases: vi.fn(),
  listWorkspaceConversations: vi.fn(),
  listAgentRuns: vi.fn(),
  streamWorkspaceChat: vi.fn(),
  getAssistantConfig: vi.fn(),
  streamAssistantTurn: vi.fn(),
  cancelAssistantTurn: vi.fn(),
  getConversation: vi.fn(),
  renameConversation: vi.fn(),
  deleteConversation: vi.fn(),
  submitFeedback: vi.fn(),
  getAgentRun: vi.fn(),
  streamAgentRun: vi.fn(),
  cancelAgentRun: vi.fn(),
  decideAgentApproval: vi.fn(),
}));
const navigation = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn() }));
const searchParams = new URLSearchParams();
const session = vi.hoisted(() => ({
  status: "authenticated" as "loading" | "authenticated",
  token: "token",
  user: { id: "user", role: "user", display_name: "User", is_demo: false },
  currentWorkspaceId: "workspace-1",
  currentWorkspace: { id: "workspace-1", name: "研发", current_user_role: "member" },
  setCurrentWorkspaceId: vi.fn(),
  refreshSession: vi.fn(),
  preferences: { always_show_handling: true, expires_at: null },
  error: "",
}));

vi.mock("next/navigation", () => ({
  useRouter: () => navigation,
  useSearchParams: () => searchParams,
  usePathname: () => "/",
}));
vi.mock("@/components/app-session-provider", () => ({
  useAppSession: () => session,
}));
vi.mock("@/components/unsaved-changes-provider", () => ({ useUnsavedChangesOwner: vi.fn() }));
vi.mock("@/lib/api/domains/knowledge-bases", () => ({ listKnowledgeBases: api.listKnowledgeBases }));
vi.mock("@/lib/api/domains/chat", () => ({
  deleteConversation: api.deleteConversation,
  getConversation: api.getConversation,
  listWorkspaceConversations: api.listWorkspaceConversations,
  renameConversation: api.renameConversation,
  streamWorkspaceChat: api.streamWorkspaceChat,
  submitFeedback: api.submitFeedback,
}));
vi.mock("@/lib/api/domains/agent-runs", () => ({
  cancelAgentRun: api.cancelAgentRun,
  decideAgentApproval: api.decideAgentApproval,
  getAgentRun: api.getAgentRun,
  listAgentRuns: api.listAgentRuns,
  streamAgentRun: api.streamAgentRun,
}));
vi.mock("@/lib/api/domains/assistant", () => ({
  cancelAssistantTurn: api.cancelAssistantTurn,
  getAssistantConfig: api.getAssistantConfig,
  streamAssistantTurn: api.streamAssistantTurn,
}));

import Home from "./page";

function TestApp() {
  return <QueryProvider><OverlayProvider><Home /></OverlayProvider></QueryProvider>;
}

const citation = {
  chunk_id: "chunk-1",
  source_available: true,
  chunk_seq: 2,
  document_id: "document-1",
  filename: "报销制度.pdf",
  version_no: 2,
  source_ref: "page:3",
  score: 0.9,
  rerank_score: 0.95,
  snippet: "报销应在七个工作日内提交。",
  page: 3,
  heading_path: "财务 > 报销",
  knowledge_base_id: "kb-1",
  knowledge_base_name: "财务制度",
};

function chatMessage(id: string, role: "user" | "assistant", content: string, extras = {}) {
  return { id, role, message_kind: "chat", content, citations: [], ...extras };
}

function savedConversation(id: string, messages: object[]) {
  return {
    id,
    workspace_id: "workspace-1",
    knowledge_base_id: "kb-1",
    knowledge_bases: [{ id: "kb-1", name: "财务制度" }],
    title: "问答会话",
    messages,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

async function sendQuestion(question: string) {
  const input = await screen.findByLabelText("助手输入");
  fireEvent.change(input, { target: { value: question } });
  fireEvent.keyDown(input, { key: "Enter" });
  await waitFor(() => expect(api.streamAssistantTurn).toHaveBeenCalledOnce());
}

async function beginAnswer() {
  const stream = deferred<void>();
  api.streamAssistantTurn.mockReturnValue(stream.promise);
  const view = render(<TestApp />);
  await sendQuestion("报销流程是什么？");
  const [, , , emit, signal] = api.streamAssistantTurn.mock.calls[0] as [
    string, string, unknown, (event: object) => void, AbortSignal,
  ];
  return {
    ...view,
    signal,
    send: (event: object) => act(() => emit({ turn_id: "turn-test", ...event })),
    finish: () => act(async () => stream.resolve()),
  };
}

describe("Unified assistant", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    searchParams.delete("mode");
    searchParams.delete("kb");
    searchParams.delete("q");
    searchParams.delete("conversation");
    searchParams.delete("run");
    session.status = "authenticated";
    session.token = "token";
    session.currentWorkspaceId = "workspace-1";
    session.currentWorkspace = { id: "workspace-1", name: "研发", current_user_role: "member" };
    session.user = { id: "user", role: "user", display_name: "User", is_demo: false };
    api.listKnowledgeBases.mockResolvedValue([{
      id: "kb-1",
      workspace_id: "workspace-1",
      workspace_name: "研发",
      name: "财务制度",
      description: "",
      embedding_model: "dev",
      status: "active",
      document_count: 1,
      current_user_permission: "read",
      publish_policy: "auto",
      enabled_tools: [],
      can_manage_members: false,
      created_at: "2026-07-17T00:00:00Z",
      updated_at: "2026-07-17T00:00:00Z",
    }]);
    api.listWorkspaceConversations.mockResolvedValue([]);
    api.listAgentRuns.mockResolvedValue([]);
    api.getAssistantConfig.mockResolvedValue({ assistant_entry_mode: "auto" });
    api.cancelAssistantTurn.mockResolvedValue({
      turn_id: "turn-stop",
      status: "cancel_requested",
    });
    api.getConversation.mockResolvedValue(savedConversation("conversation-1", [
      chatMessage("user-message-1", "user", "报销期限是什么？"),
      chatMessage("message-1", "assistant", "报销应在七个工作日内提交 [1]。", {
        verification_status: "supported",
        verification_reason: "supported",
        citations: [citation],
      }),
    ]));
    api.streamAssistantTurn.mockImplementation(async (
      _token: string,
      _workspaceId: string,
      _payload: unknown,
      onEvent: (event: Record<string, unknown>) => void,
      _signal: AbortSignal,
    ) => {
      onEvent({ type: "route_decided", route: "answer", reason: "default_information_request", handling: "auto" });
      onEvent({ type: "started", conversation_id: "conversation-1", user_message_id: "user-message-1" });
      onEvent({ type: "delta", delta: "报销应在七个工作日内提交 [1]。" });
      onEvent({
        type: "done",
        message_id: "message-1",
        conversation_id: "conversation-1",
        citations: [citation],
        confidence: 0.9,
        verification_status: "supported",
        verification_reason: "supported",
      });
    });
  });

  it("shows only the current phase until the saved correction and its sources can be displayed", async () => {
    const result = deferred<object>();
    api.getConversation.mockReturnValue(result.promise);
    const turn = await beginAnswer();
    expect(screen.getByText("正在处理你的问题…")).toBeVisible();
    turn.send({ type: "started", conversation_id: "conversation-1", user_message_id: "user-message-1" });
    searchParams.set("conversation", "conversation-1");
    turn.rerender(<TestApp />);
    turn.send({ type: "phase", stage: "retrieving" });
    expect(screen.getByText("正在查找相关资料…")).toBeVisible();
    turn.send({
      type: "phase",
      stage: "context_packed",
      context: { evidence_filenames: ["差旅报销制度.pdf", "财务审批指南.md", "IT 规范.md"] },
    });
    expect(screen.getByText(/已定位：/)).toHaveTextContent("《差旅报销制度》");
    expect(screen.getByText(/已定位：/)).toHaveTextContent("等 3 篇资料");
    turn.send({ type: "delta", delta: "错误草稿", provisional: true });
    turn.send({ type: "phase", stage: "verifying" });
    turn.send({ type: "verification", supported: false, status: "partial", reason: "coverage_incomplete" });
    expect(screen.getByText("正在核对回答和引用来源…")).toBeVisible();
    expect(screen.getByText(/已定位：/)).toHaveTextContent("《差旅报销制度》");
    turn.send({ type: "correction_start", reason: "coverage_incomplete" });
    turn.send({ type: "delta", delta: "已修正但未保存", provisional: false });
    expect(screen.queryByText("错误草稿")).not.toBeInTheDocument();
    expect(screen.queryByText("已修正但未保存")).not.toBeInTheDocument();
    expect(api.getConversation).not.toHaveBeenCalled();
    turn.send({ type: "done", conversation_id: "conversation-1", message_id: "message-1", citations: [citation] });
    await turn.finish();
    expect(screen.getByText("正在加载最终结果…")).toBeVisible();
    expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "查看引用 1" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "有帮助" })).not.toBeInTheDocument();
    expect(api.getConversation).toHaveBeenCalledOnce();
    await act(async () => result.resolve(savedConversation("conversation-1", [
      chatMessage("user-message-1", "user", "报销流程是什么？"),
      chatMessage("message-1", "assistant", "已保存的部分回答 [1]。", {
        verification_status: "partial", citations: [citation],
      }),
    ])));
    expect(screen.getAllByText(/已保存的部分回答/)).toHaveLength(1);
    expect(screen.getByRole("button", { name: "查看引用 1" })).toBeVisible();
    expect(screen.getByText(/部分回答：仅保留有依据的内容/)).toBeVisible();
    expect(screen.getByRole("button", { name: "有帮助" })).toBeVisible();
    expect(screen.getByRole("button", { name: "报告未解决的问题" })).toBeVisible();
    expect(screen.queryByText("正在加载最终结果…")).not.toBeInTheDocument();
  });

  it("retries a failed final read by message ID without submitting another question", async () => {
    api.getConversation.mockRejectedValueOnce(new Error("网络暂时不可用"));
    const turn = await beginAnswer();
    turn.send({ type: "started", conversation_id: "conversation-1", user_message_id: "user-message-1" });
    turn.send({ type: "error", code: "model_budget_exhausted", message: "额度已用尽。" });
    turn.send({ type: "done", conversation_id: "conversation-1", message_id: "budget-message", citations: [] });
    await turn.finish();
    expect(await screen.findByText("本轮结果已保存，暂时无法加载。")).toBeVisible();
    api.getConversation.mockResolvedValueOnce(savedConversation("conversation-1", [
      chatMessage("user-message-1", "user", "报销流程是什么？"),
      chatMessage("budget-message", "assistant", "今天的模型额度已用尽。", {
        verification_status: "unsupported", verification_reason: "budget_exhausted",
      }),
    ]));
    fireEvent.click(screen.getByRole("button", { name: "重新加载回答" }));
    expect(await screen.findByText("今天的模型额度已用尽。")).toBeVisible();
    expect(screen.queryByText("额度已用尽。")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "有帮助" })).not.toBeInTheDocument();
    expect(api.streamAssistantTurn).toHaveBeenCalledOnce();
    expect(api.getConversation).toHaveBeenCalledTimes(2);
  });

  it("recovers only the saved answer for the disconnected turn", async () => {
    const asked = chatMessage("user-message-1", "user", "报销流程是什么？");
    const later = [
      chatMessage("later-user", "user", "另一轮的问题"),
      chatMessage("later-answer", "assistant", "另一轮的回答"),
    ];
    api.getConversation.mockResolvedValueOnce(savedConversation("conversation-1", [asked, ...later]));
    const turn = await beginAnswer();
    turn.send({ type: "started", conversation_id: "conversation-1", user_message_id: asked.id });
    turn.send({ type: "delta", delta: "断线前的草稿" });
    await turn.finish();
    expect(await screen.findByText("连接已断开，暂时无法确认本轮结果。")).toBeVisible();
    expect(screen.queryByText("另一轮的回答")).not.toBeInTheDocument();
    api.getConversation.mockResolvedValueOnce(savedConversation("conversation-1", [
      asked, chatMessage("message-1", "assistant", "这是服务端已保存的回答。"), ...later,
    ]));
    fireEvent.click(screen.getByRole("button", { name: "重新检查" }));
    expect(await screen.findByText("这是服务端已保存的回答。")).toBeVisible();
    expect(screen.queryByText("断线前的草稿")).not.toBeInTheDocument();
    expect(api.streamAssistantTurn).toHaveBeenCalledOnce();
  });

  it("ignores a final result that arrives after the user opens another conversation", async () => {
    const oldResult = deferred<object>();
    api.getConversation.mockReturnValueOnce(oldResult.promise).mockResolvedValueOnce(savedConversation("conversation-new", [
      chatMessage("new-user", "user", "另一个会话的问题"),
    ]));
    const turn = await beginAnswer();
    turn.send({ type: "started", conversation_id: "conversation-1", user_message_id: "user-message-1" });
    turn.send({ type: "done", conversation_id: "conversation-1", message_id: "message-1", citations: [] });
    searchParams.set("conversation", "conversation-new");
    turn.rerender(<TestApp />);
    expect(await screen.findByText("另一个会话的问题")).toBeVisible();
    expect(turn.signal.aborted).toBe(true);
    await act(async () => oldResult.resolve(savedConversation("conversation-1", [
      chatMessage("message-1", "assistant", "旧会话的最终答案"),
    ])));
    await turn.finish();
    expect(screen.queryByText("旧会话的最终答案")).not.toBeInTheDocument();
    expect(screen.getByText("另一个会话的问题")).toBeVisible();
  });

  it("sends directly from the landing composer and opens inline sources", async () => {
    render(<TestApp />);
    const input = await screen.findByLabelText("助手输入");
    fireEvent.change(input, { target: { value: "报销期限是什么？" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(api.streamAssistantTurn).toHaveBeenCalledTimes(1));
    expect(api.streamAssistantTurn.mock.calls[0][1]).toBe("workspace-1");
    expect(api.streamAssistantTurn.mock.calls[0][2]).toEqual({
      conversation_id: null,
      input: "报销期限是什么？",
      handling: "auto",
      knowledge_base_ids: ["kb-1"],
      task_knowledge_base_id: "kb-1",
    });
    expect(await screen.findByText("查看 1 个来源")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "查看引用 1" }));
    expect(screen.getByRole("dialog", { name: "来源详情" })).toBeInTheDocument();
    expect(screen.getAllByText("报销应在七个工作日内提交。").length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole("button", { name: /^关闭$/ }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "来源详情" })).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "打开详情" }));
    expect(screen.getByRole("dialog", { name: "来源详情" })).toBeInTheDocument();
    expect(navigation.replace).toHaveBeenCalledWith("/?conversation=conversation-1", { scroll: false });
  });

  it("does not submit an empty scope while knowledge bases are loading", async () => {
    let resolveKnowledgeBases: ((value: unknown[]) => void) | undefined;
    api.listKnowledgeBases.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveKnowledgeBases = resolve;
      }),
    );
    render(<TestApp />);
    const input = await screen.findByLabelText("助手输入");
    fireEvent.change(input, { target: { value: "报销期限是什么？" } });

    expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(api.streamAssistantTurn).not.toHaveBeenCalled();

    await act(async () => {
      resolveKnowledgeBases?.([{
        id: "kb-delayed",
        workspace_id: "workspace-1",
        workspace_name: "研发",
        name: "延迟加载的制度",
        description: "",
        embedding_model: "dev",
        status: "active",
        document_count: 1,
        current_user_permission: "read",
        publish_policy: "auto",
        enabled_tools: [],
        can_manage_members: false,
        created_at: "2026-07-17T00:00:00Z",
        updated_at: "2026-07-17T00:00:00Z",
      }]);
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "发送" })).toBeEnabled();
    });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(api.streamAssistantTurn).toHaveBeenCalledOnce());
    expect(api.streamAssistantTurn.mock.calls[0][2]).toMatchObject({
      knowledge_base_ids: ["kb-delayed"],
    });
  });

  it("uses one entry with a compact handling override", async () => {
    render(<TestApp />);
    await screen.findByLabelText("助手输入");
    expect(screen.queryByRole("tab", { name: "办任务" })).not.toBeInTheDocument();
    const handlingGroup = screen.getByRole("radiogroup", { name: "处理方式" });
    expect(handlingGroup).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "自动", checked: true })).toBeInTheDocument();
    expect(api.streamAssistantTurn).not.toHaveBeenCalled();
  });

  it("shows high-quality starter prompts alongside scope chips and adapts to GitLab handbook workspaces", async () => {
    const { rerender } = render(<TestApp />);

    expect(await screen.findByRole("button", { name: "财务制度" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "全部资料（1）" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "VPN 是什么，能做什么？" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "如何申请新的系统访问权限？" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "公司设备丢失后应该怎么处理？" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "帮我创建一个 VPN 故障工单" })).toBeInTheDocument();

    session.user = { ...session.user, is_demo: true };
    rerender(<TestApp />);
    expect(await screen.findByRole("button", { name: "VPN 是什么，能做什么？" })).toBeInTheDocument();
    expect(screen.queryByText("当前可检索：")).not.toBeInTheDocument();

    session.user = { ...session.user, is_demo: false };
    api.listKnowledgeBases.mockResolvedValue([{ id: "kb-gitlab", name: "GitLab Handbook - How it works", status: "active" }]);
    session.currentWorkspaceId = "workspace-gitlab";
    rerender(<TestApp />);
    expect(await screen.findByRole("button", { name: /员工设置系统密码时/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /业务连续性计划（BCP）/ })).toBeInTheDocument();
  });

  it("clears the composer draft even when the submitted text has trailing spaces or newlines", async () => {
    render(<TestApp />);
    const input = await screen.findByLabelText("助手输入");
    fireEvent.change(input, { target: { value: "报销期限是什么？  \n" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));

    await waitFor(() => expect(api.streamAssistantTurn).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(input).toHaveValue(""));
  });

  it("opens the source Conversation after a task starter prompt creates a run", async () => {
    session.user = { ...session.user, is_demo: true };
    api.getAgentRun.mockResolvedValue({
      id: "task-run-1",
      knowledge_base_id: "kb-1",
      workspace_id: "workspace-1",
      source_conversation_id: "task-conversation-1",
      execution_mode: "simulated",
      simulated: true,
      routing_mode: "task",
      routing_reason: "demo_write",
      input: "帮我创建一个 VPN 故障工单",
      status: "awaiting_approval",
      trace_id: "trace-1",
      result: {},
      error: null,
      steps: [],
      approvals: [],
    });
    api.getConversation.mockResolvedValue({
      id: "task-conversation-1",
      workspace_id: "workspace-1",
      knowledge_base_id: "kb-1",
      knowledge_bases: [{ id: "kb-1", name: "财务制度" }],
      user_id: "user",
      title: "帮我创建一个 VPN 故障工单",
      created_at: "2026-08-16T10:00:00Z",
      updated_at: "2026-08-16T10:00:00Z",
      messages: [],
    });
    api.streamAssistantTurn.mockImplementation(async (
      _token: string,
      _workspaceId: string,
      _payload: unknown,
      onEvent: (event: Record<string, unknown>) => void,
    ) => {
      onEvent({ type: "route_decided", route: "task", reason: "explicit", handling: "task" });
      onEvent({ type: "run_started", run_id: "task-run-1", trace_id: "trace-1", status: "planning" });
      onEvent({ type: "done", run_id: "task-run-1" });
    });
    render(<TestApp />);

    fireEvent.click(await screen.findByRole("button", { name: "帮我创建一个 VPN 故障工单" }));

    await waitFor(() => expect(navigation.replace).toHaveBeenCalledWith(
      "/?conversation=task-conversation-1",
      { scroll: false },
    ));
    expect(await screen.findByText("帮我创建一个 VPN 故障工单", { selector: "header p" })).toBeInTheDocument();
  });

  it("guides a workspace owner to configure an empty knowledge base scope", async () => {
    session.currentWorkspace = { id: "workspace-1", name: "研发", current_user_role: "owner" };
    api.listKnowledgeBases.mockResolvedValue([]);
    render(<TestApp />);

    expect(await screen.findByText("当前工作区没有可用资料")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "管理知识库" })).toHaveAttribute("href", "/kb");
    expect(screen.queryByRole("button", { name: "VPN 是什么，能做什么？" })).not.toBeInTheDocument();
  });

  it("guides a member to switch workspaces when no knowledge base is available", async () => {
    api.listKnowledgeBases.mockResolvedValue([]);
    render(<TestApp />);

    expect(await screen.findByText("当前工作区没有可用资料")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "切换工作区" })).toHaveAttribute("href", "/workspaces");
  });

  it("lets an administrator approve a redacted Demo task from the pending queue", async () => {
    session.user = { id: "admin", role: "admin", display_name: "Admin", is_demo: false };
    session.currentWorkspace = { id: "workspace-1", name: "研发", current_user_role: "platform_admin" };
    api.listAgentRuns.mockResolvedValue([{
      id: "demo-run",
      knowledge_base_id: "kb-1",
      workspace_id: "workspace-1",
      source_conversation_id: null,
      execution_mode: "simulated",
      simulated: true,
      routing_mode: "task",
      routing_reason: "demo_write",
      input: "Demo 模拟写操作",
      status: "awaiting_approval",
      trace_id: "redacted",
      error: null,
      pending_approval: true,
      pending_approval_id: "demo-approval",
      pending_approval_tool: "create_ticket",
      pending_approval_expires_at: "2026-08-16T12:00:00Z",
      model_cost: 0,
      created_at: "2026-08-16T10:00:00Z",
      updated_at: "2026-08-16T10:00:00Z",
    }]);
    api.decideAgentApproval.mockResolvedValue({});
    render(<TestApp />);

    fireEvent.click(await screen.findByRole("button", { name: "待审批任务" }));
    expect(await screen.findByText("Demo 模拟写操作")).toBeInTheDocument();
    expect(screen.queryByText("访客的原始问题")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "批准" }));
    await waitFor(() => expect(api.decideAgentApproval).toHaveBeenCalledWith(
      "token",
      "demo-run",
      "demo-approval",
      "approved",
    ));
  });

  it("hides the pending approval button when no approvals are assigned to the current user", async () => {
    api.listAgentRuns.mockResolvedValue([]);
    render(<TestApp />);

    expect(await screen.findByLabelText("助手输入")).toBeVisible();
    await waitFor(() => expect(api.listAgentRuns).toHaveBeenCalledWith("token", { pendingApprovalFor: true, limit: 50 }));
    expect(screen.queryByRole("button", { name: "待审批任务" })).not.toBeInTheDocument();
  });

  it("does not mount or poll pending approvals for demo visitors", async () => {
    const previousUser = session.user;
    session.user = { ...session.user, is_demo: true };
    try {
      render(<TestApp />);

      expect(await screen.findByLabelText("助手输入")).toBeVisible();
      expect(screen.queryByRole("button", { name: "待审批任务" })).not.toBeInTheDocument();
      expect(api.listAgentRuns).not.toHaveBeenCalled();
    } finally {
      session.user = previousUser;
    }
  });

  it("prefills a deep-linked question without sending it", async () => {
    searchParams.set("q", "只预填，不发送");
    render(<TestApp />);

    expect(await screen.findByLabelText("助手输入")).toHaveValue("只预填，不发送");
    expect(api.streamAssistantTurn).not.toHaveBeenCalled();
  });

  it("keeps a failed question ready for an explicit retry", async () => {
    api.streamAssistantTurn.mockRejectedValueOnce(new Error("网络暂时不可用"));
    render(<TestApp />);
    const input = await screen.findByLabelText("助手输入");
    fireEvent.change(input, { target: { value: "报销期限是什么？" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(await screen.findByText("网络暂时不可用")).toBeInTheDocument();
    expect(input).toHaveValue("报销期限是什么？");
    expect(screen.queryByText("你")).not.toBeInTheDocument();
    expect(screen.queryByText("AI 正在回答")).not.toBeInTheDocument();
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(api.streamAssistantTurn).toHaveBeenCalledTimes(2));
  });

  it("cleans up optimistic messages when the stream ends with permission_denied and no done", async () => {
    api.streamAssistantTurn.mockImplementation(async (
      _token: string,
      _workspaceId: string,
      _payload: unknown,
      onEvent: (event: Record<string, unknown>) => void,
      _signal: AbortSignal,
    ) => {
      onEvent({ type: "route_decided", route: "answer", reason: "default_information_request", handling: "auto" });
      onEvent({ type: "permission_denied", code: "kb_access_revoked", message: "你已无权访问该知识库。" });
    });
    render(<TestApp />);
    const input = await screen.findByLabelText("助手输入");
    fireEvent.change(input, { target: { value: "无权限的问题" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(await screen.findByText("你已无权访问该知识库。")).toBeInTheDocument();
    await waitFor(() => expect(input).toHaveValue("无权限的问题"));
    expect(screen.queryByText("AI 正在回答")).not.toBeInTheDocument();
    expect(screen.queryByText("你")).not.toBeInTheDocument();
  });

  it("offers to switch a denied task to an answer without retyping or retrying the task", async () => {
    api.getConversation.mockResolvedValueOnce(savedConversation("conversation-fallback", [
      chatMessage("user-message-fallback", "user", "帮我创建一个 VPN 故障工单"),
      chatMessage("message-fallback", "assistant", "VPN 故障请先重启客户端 [1]。", {
        verification_status: "supported", citations: [citation],
      }),
    ]));
    api.streamAssistantTurn.mockImplementation(async (
      _token: string,
      _workspaceId: string,
      payload: { handling: string },
      onEvent: (event: Record<string, unknown>) => void,
      _signal: AbortSignal,
    ) => {
      if (payload.handling !== "answer") {
        onEvent({ type: "route_decided", route: "task", reason: "explicit", handling: "task" });
        onEvent({
          type: "permission_denied",
          code: "agent_write_permission_required",
          message: "任务包含写入步骤，但你当前没有写权限。",
          fallback_handling: "answer",
        });
        return;
      }
      onEvent({ type: "route_decided", route: "answer", reason: "explicit", handling: "answer" });
      onEvent({ type: "started", conversation_id: "conversation-fallback", user_message_id: "user-message-fallback" });
      onEvent({ type: "delta", delta: "VPN 故障请先重启客户端 [1]。" });
      onEvent({
        type: "done",
        message_id: "message-fallback",
        conversation_id: "conversation-fallback",
        citations: [citation],
        confidence: 0.9,
        verification_status: "supported",
        verification_reason: "supported",
      });
    });
    render(<TestApp />);
    const input = await screen.findByLabelText("助手输入");
    fireEvent.change(input, { target: { value: "帮我创建一个 VPN 故障工单" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(await screen.findByText("任务包含写入步骤，但你当前没有写权限。")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getAllByText("帮我创建一个 VPN 故障工单", { selector: "article p" })).toHaveLength(1);
    await waitFor(() => expect(input).toHaveValue(""));

    fireEvent.click(screen.getByRole("button", { name: "改为查资料" }));

    await waitFor(() => expect(api.streamAssistantTurn).toHaveBeenCalledTimes(2));
    expect(api.streamAssistantTurn.mock.calls[1][2]).toMatchObject({
      input: "帮我创建一个 VPN 故障工单",
      handling: "answer",
    });
    expect(await screen.findByText("查看 1 个来源")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "改为查资料" })).not.toBeInTheDocument();
    expect(screen.getAllByText("帮我创建一个 VPN 故障工单", { selector: "article p" })).toHaveLength(1);
    expect(api.streamAssistantTurn.mock.calls.filter((call) => (call[2] as { handling: string }).handling === "task")).toHaveLength(0);
  });

  it("returns the question to the composer when the answer fallback is dismissed", async () => {
    api.streamAssistantTurn.mockImplementation(async (
      _token: string,
      _workspaceId: string,
      _payload: unknown,
      onEvent: (event: Record<string, unknown>) => void,
      _signal: AbortSignal,
    ) => {
      onEvent({ type: "route_decided", route: "task", reason: "explicit", handling: "auto" });
      onEvent({
        type: "permission_denied",
        code: "task_knowledge_base_access_denied",
        message: "所选任务知识库不在当前资料范围或已无权访问。",
        fallback_handling: "answer",
      });
    });
    render(<TestApp />);
    const input = await screen.findByLabelText("助手输入");
    fireEvent.change(input, { target: { value: "帮我更新工单 IT-42" } });
    fireEvent.keyDown(input, { key: "Enter" });

    fireEvent.click(await screen.findByRole("button", { name: "取消" }));

    await waitFor(() => expect(input).toHaveValue("帮我更新工单 IT-42"));
    expect(screen.queryByText("帮我更新工单 IT-42", { selector: "article p" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "改为查资料" })).not.toBeInTheDocument();
    expect(api.streamAssistantTurn).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["permission_denied", "你没有执行任务的权限。"],
    ["user_budget_exhausted", "今日个人模型额度已用尽。"],
  ])("removes a reused clarification row after pre-start %s", async (terminalType, message) => {
    api.streamAssistantTurn.mockImplementation(async (
      _token: string,
      _workspaceId: string,
      _payload: unknown,
      onEvent: (event: Record<string, unknown>) => void,
      _signal: AbortSignal,
    ) => {
      if (api.streamAssistantTurn.mock.calls.length === 1) {
        onEvent({ type: "route_decided", route: "clarify", reason: "ambiguous", handling: "auto" });
        onEvent({
          type: "clarification_required",
          message: "请选择处理方式",
          options: [
            { handling: "answer", label: "只查资料" },
            { handling: "task", label: "执行任务" },
          ],
        });
        return;
      }
      onEvent({ type: "route_decided", route: "task", reason: "explicit", handling: "task" });
      onEvent({ type: terminalType, code: terminalType, message });
    });
    render(<TestApp />);
    const input = await screen.findByLabelText("助手输入");
    fireEvent.change(input, { target: { value: "创建 VPN 工单" } });
    fireEvent.keyDown(input, { key: "Enter" });

    fireEvent.click(await screen.findByRole("button", { name: "执行任务" }));

    expect(await screen.findByText(message)).toBeInTheDocument();
    await waitFor(() => expect(input).toHaveValue("创建 VPN 工单"));
    expect(screen.queryByText("创建 VPN 工单", { selector: "article p" })).not.toBeInTheDocument();
  });

  it("finalizes the answer bubble when the stream ends with error and no done", async () => {
    api.streamAssistantTurn.mockImplementation(async (
      _token: string,
      _workspaceId: string,
      _payload: unknown,
      onEvent: (event: Record<string, unknown>) => void,
      _signal: AbortSignal,
    ) => {
      onEvent({ type: "route_decided", route: "answer", reason: "default_information_request", handling: "auto" });
      onEvent({ type: "started", conversation_id: "conversation-err", user_message_id: "user-message-err" });
      onEvent({ type: "error", code: "workspace_budget_exhausted", message: "工作区预算已用尽。" });
    });
    render(<TestApp />);
    const input = await screen.findByLabelText("助手输入");
    fireEvent.change(input, { target: { value: "预算内的问题" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(await screen.findByText("工作区预算已用尽。")).toBeInTheDocument();
    expect(screen.getAllByText("预算内的问题").length).toBeGreaterThan(0);
    await waitFor(() => expect(screen.queryByText("AI 正在回答")).not.toBeInTheDocument());
  });

  it("keeps the subscription open until cancellation is confirmed and shows the saved notice once", async () => {
    api.getConversation.mockResolvedValueOnce(savedConversation("conversation-stop", [
      chatMessage("user-message-stop", "user", "报销流程是什么？"),
      chatMessage("message-stop", "assistant", "本轮生成已停止。", {
        verification_status: "unsupported", verification_reason: "generation_cancelled",
      }),
    ]));
    const turn = await beginAnswer();
    turn.send({ type: "started", conversation_id: "conversation-stop", user_message_id: "user-message-stop" });
    fireEvent.click(screen.getByRole("button", { name: "停止" }));
    expect(await screen.findByText("正在停止生成…")).toBeVisible();
    expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
    expect(turn.signal.aborted).toBe(false);
    expect(screen.queryByText("本轮生成已停止。")).not.toBeInTheDocument();
    turn.send({ type: "error", code: "generation_cancelled", message: "本轮生成已取消，请查询会话获取最终状态。" });
    await turn.finish();

    expect(await screen.findAllByText("本轮生成已停止。")).toHaveLength(1);
    expect(api.cancelAssistantTurn).toHaveBeenCalledWith("token", "turn-test");
    expect(screen.getByText("报销流程是什么？", { selector: "article p" })).toBeInTheDocument();
    expect(screen.getByLabelText("助手输入")).toHaveValue("");
    expect(screen.queryByRole("button", { name: "有帮助" })).not.toBeInTheDocument();
  });

  it("displays a saved answer if completion wins the race with a stop request", async () => {
    const cancellation = deferred<object>();
    api.cancelAssistantTurn.mockReturnValueOnce(cancellation.promise);
    const turn = await beginAnswer();
    turn.send({ type: "started", conversation_id: "conversation-1", user_message_id: "user-message-1" });
    fireEvent.click(screen.getByRole("button", { name: "停止" }));
    turn.send({ type: "done", conversation_id: "conversation-1", message_id: "message-1", citations: [] });
    await act(async () => cancellation.resolve({ status: "completed" }));
    await turn.finish();
    expect(await screen.findByText("查看 1 个来源")).toBeVisible();
    expect(screen.queryByText("本轮生成已停止。")).not.toBeInTheDocument();
    expect(turn.signal.aborted).toBe(false);
  });

  it("continues to receive the saved answer when a stop request fails", async () => {
    api.cancelAssistantTurn.mockRejectedValueOnce(new Error("暂时无法连接"));
    const turn = await beginAnswer();
    turn.send({ type: "started", conversation_id: "conversation-1", user_message_id: "user-message-1" });
    fireEvent.click(screen.getByRole("button", { name: "停止" }));
    expect(await screen.findByText("暂时无法确认是否已停止。")).toBeVisible();
    expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
    expect(turn.signal.aborted).toBe(false);
    turn.send({ type: "done", conversation_id: "conversation-1", message_id: "message-1", citations: [] });
    await turn.finish();
    expect(await screen.findByText("查看 1 个来源")).toBeVisible();
    expect(screen.queryByText("暂时无法确认是否已停止。")).not.toBeInTheDocument();
  });

  it("does not reopen an old deep link after an explicit workspace switch", async () => {
    searchParams.set("conversation", "conversation-old");
    api.getConversation.mockResolvedValue({
      id: "conversation-old",
      workspace_id: "workspace-1",
      knowledge_base_id: "kb-1",
      knowledge_bases: [{ id: "kb-1", name: "财务制度" }],
      user_id: "user",
      title: "旧会话",
      created_at: "2026-07-17T00:00:00Z",
      updated_at: "2026-07-17T00:00:00Z",
      messages: [],
    });
    const view = render(<TestApp />);
    await waitFor(() => expect(api.getConversation).toHaveBeenCalledTimes(1));

    session.currentWorkspaceId = "workspace-2";
    session.currentWorkspace = { id: "workspace-2", name: "支持", current_user_role: "member" };
    view.rerender(<TestApp />);

    await waitFor(() => expect(navigation.replace).toHaveBeenCalledWith("/", { scroll: false }));
    expect(api.getConversation).toHaveBeenCalledTimes(1);
  });

  it("loads a Conversation deep link after the restored token becomes available", async () => {
    searchParams.set("conversation", "conversation-restored");
    searchParams.set("q", "预填的问题");
    session.status = "loading";
    session.token = "";
    api.getConversation.mockResolvedValue({
      id: "conversation-restored",
      workspace_id: "workspace-1",
      knowledge_base_id: "kb-1",
      knowledge_bases: [{ id: "kb-1", name: "财务制度" }],
      user_id: "user",
      title: "恢复的会话",
      created_at: "2026-07-17T00:00:00Z",
      updated_at: "2026-07-17T00:00:00Z",
      messages: [],
    });
    const view = render(<TestApp />);

    expect(api.getConversation).not.toHaveBeenCalled();
    session.status = "authenticated";
    session.token = "token";
    view.rerender(<TestApp />);

    await waitFor(() => expect(api.getConversation).toHaveBeenCalledWith("token", "conversation-restored", expect.any(AbortSignal)));
    expect(await screen.findByText("恢复的会话")).toBeInTheDocument();
    expect(screen.getByLabelText("助手输入")).toHaveValue("预填的问题");
  });

  it("keeps a cross-workspace conversation loaded from its first deep link", async () => {
    searchParams.set("conversation", "conversation-cross");
    api.getConversation.mockResolvedValue({
      id: "conversation-cross",
      workspace_id: "workspace-2",
      knowledge_base_id: "kb-2",
      knowledge_bases: [{ id: "kb-2", name: "支持知识" }],
      user_id: "user",
      title: "跨工作区会话",
      created_at: "2026-07-17T00:00:00Z",
      updated_at: "2026-07-17T00:00:00Z",
      messages: [{
        id: "message-cross",
        conversation_id: "conversation-cross",
        role: "user",
        content: "跨工作区内容",
        token_in: 0,
        token_out: 0,
        cost: 0,
        latency_ms: 0,
        confidence: null,
        verification_status: null,
        verification_reason: null,
        created_at: "2026-07-17T00:00:00Z",
        citations: [],
      }],
    });
    const view = render(<TestApp />);
    expect(await screen.findByText("跨工作区内容")).toBeInTheDocument();
    expect(session.setCurrentWorkspaceId).toHaveBeenCalledWith("workspace-2");

    session.currentWorkspaceId = "workspace-2";
    session.currentWorkspace = { id: "workspace-2", name: "支持", current_user_role: "member" };
    view.rerender(<TestApp />);

    expect(await screen.findByText("跨工作区内容")).toBeInTheDocument();
    expect(navigation.replace).not.toHaveBeenCalledWith("/", { scroll: false });
  });

  it("restores durable task status when reopening a Conversation", async () => {
    searchParams.set("conversation", "conversation-with-task");
    api.getConversation.mockResolvedValue({
      id: "conversation-with-task",
      workspace_id: "workspace-1",
      knowledge_base_id: "kb-1",
      knowledge_bases: [{ id: "kb-1", name: "财务制度" }],
      user_id: "user",
      title: "任务会话",
      created_at: "2026-07-17T00:00:00Z",
      updated_at: "2026-07-17T00:00:00Z",
      messages: [
        {
          id: "task-user-message",
          conversation_id: "conversation-with-task",
          role: "user",
          message_kind: "task",
          agent_run_id: null,
          content: "帮我创建一个 VPN 故障工单",
          token_in: 0,
          token_out: 0,
          cost: 0,
          latency_ms: 0,
          confidence: null,
          verification_status: null,
          verification_reason: null,
          created_at: "2026-07-17T00:00:00Z",
          citations: [],
        },
        {
          id: "task-assistant-message",
          conversation_id: "conversation-with-task",
          role: "assistant",
          message_kind: "task",
          agent_run_id: "run-completed",
          content: "模拟任务已完成，结果为 SIM-RUNCOMP。",
          token_in: 0,
          token_out: 0,
          cost: 0,
          latency_ms: 0,
          confidence: null,
          verification_status: null,
          verification_reason: null,
          created_at: "2026-07-17T00:00:00Z",
          citations: [],
        },
      ],
    });
    api.getAgentRun.mockResolvedValue({
      id: "run-completed",
      knowledge_base_id: "kb-1",
      workspace_id: "workspace-1",
      user_id: "user",
      source_conversation_id: "conversation-with-task",
      execution_mode: "simulated",
      simulated: true,
      routing_mode: "auto",
      routing_reason: "ticket_write",
      input: "帮我创建一个 VPN 故障工单",
      status: "completed",
      trace_id: "trace-completed",
      result: { ticket_key: "SIM-RUNCOMP" },
      error: null,
      model_cost: 0,
      created_at: "2026-07-17T00:00:00Z",
      updated_at: "2026-07-17T00:00:00Z",
      steps: [{
        id: "step-completed",
        sequence: 1,
        tool_name: "create_ticket",
        status: "completed",
        arguments: {},
        result: {},
        error: null,
      }],
      approvals: [],
    });

    render(<TestApp />);

    await waitFor(() => expect(api.getAgentRun).toHaveBeenCalledWith("token", "run-completed", expect.any(AbortSignal)));
    expect(await screen.findByText("模拟已完成")).toBeInTheDocument();
    expect(screen.getByText("最近一步：创建工单")).toBeInTheDocument();
  });
  it.each(["completed", "denied"])("refreshes an externally %s run while its inspector stays closed", async (status) => {
    searchParams.set("conversation", "poll-conversation");
    api.getConversation.mockResolvedValue(savedConversation("poll-conversation", [
      chatMessage("task-message", "assistant", "模拟任务等待你的批准。", { message_kind: "task", agent_run_id: "poll-run" }),
    ]));
    const pending = { id: "poll-run", status: "awaiting_approval", simulated: true, execution_mode: "simulated", result: {}, steps: [], approvals: [] };
    api.getAgentRun.mockResolvedValue(pending);
    render(<TestApp />);
    expect(await screen.findByText("模拟任务已提交审批。")).toBeInTheDocument();
    expect(screen.queryByText("等待你的批准", { exact: false })).not.toBeInTheDocument();
    api.getAgentRun.mockResolvedValue({ ...pending, status, result: status === "completed" ? { ticket_key: "SIM-POLL" } : {} });
    expect(await screen.findByText(status === "completed" ? "模拟已完成" : "已拒绝", {}, { timeout: 4000 })).toBeInTheDocument();
    expect(screen.queryByText("模拟任务已提交审批。")).not.toBeInTheDocument();
    expect(api.decideAgentApproval).not.toHaveBeenCalled();
  });

  it("keeps the draft and explains a provider preflight failure", async () => {
    api.streamAssistantTurn.mockImplementation(async (_token, _workspace, _payload, emit) => {
      emit({ type: "error", code: "provider_connection_not_ready", message: "回答模型暂不可用。请联系平台管理员检查连接配置。" });
    });
    render(<TestApp />);
    await sendQuestion("报销材料有哪些？");
    expect(await screen.findByText(/请联系平台管理员检查连接配置/)).toBeInTheDocument();
    expect(screen.getByLabelText("助手输入")).toHaveValue("报销材料有哪些？");
    expect(api.getConversation).not.toHaveBeenCalled();
  });

});
