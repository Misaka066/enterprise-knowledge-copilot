import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { FeedbackCasesPanel } from "./FeedbackCasesPanel";
import { ApiError } from "@/lib/api/transport";
import type { FeedbackCase } from "@/lib/api/types";

const api = vi.hoisted(() => ({
  listFeedbackCases: vi.fn(),
  transitionFeedbackCase: vi.fn(),
  updateFeedbackCase: vi.fn(),
  runFeedbackCaseRegression: vi.fn(),
  createFeedbackCaseEvalQuestion: vi.fn(),
  getFeedbackCaseTrace: vi.fn(),
  listWorkspaceMembers: vi.fn(),
}));

vi.mock("@/lib/api/domains/feedback-cases", () => ({
  listFeedbackCases: api.listFeedbackCases,
  transitionFeedbackCase: api.transitionFeedbackCase,
  updateFeedbackCase: api.updateFeedbackCase,
  runFeedbackCaseRegression: api.runFeedbackCaseRegression,
  createFeedbackCaseEvalQuestion: api.createFeedbackCaseEvalQuestion,
  getFeedbackCaseTrace: api.getFeedbackCaseTrace,
}));
vi.mock("@/lib/api/domains/workspaces", () => ({
  listWorkspaceMembers: api.listWorkspaceMembers,
}));

function feedbackCase(overrides: Partial<FeedbackCase> = {}): FeedbackCase {
  return {
    id: "case-1",
    workspace_id: "workspace",
    knowledge_base_id: "kb-1",
    scope_knowledge_base_ids: ["kb-1"],
    conversation_id: "conversation-1",
    message_id: "message-1",
    reporter_id: "reporter",
    source_kind: "issue_report",
    reporter_reason: "wrong_refusal",
    reporter_comment: "手册第 3 节有写",
    question_text: "VPN 首次接入需要哪些步骤？",
    regression_question: "VPN 首次接入需要哪些步骤？",
    regression_question_source: "original",
    answer_text: "知识库暂未覆盖该问题。",
    verification_status: "unsupported",
    verification_reason: "no_context",
    citations: [],
    status: "fixed",
    category: "wrong_refusal",
    assignee_id: null,
    linked_document_version_id: "version-2",
    linked_document_id: "document-1",
    linked_min_version_no: 2,
    fix_changed_at: null,
    fix_changed_reason: null,
    linked_eval_question_id: null,
    regression_status: "failed",
    regression_detail: { mode: "answer", verification_status: "unsupported", linked_version_cited: false },
    regression_at: "2026-09-22T08:00:00Z",
    handler_note: "",
    user_visible_reply: "",
    replied_at: null,
    resolved_at: null,
    created_at: "2026-09-22T07:00:00Z",
    updated_at: "2026-09-22T08:00:00Z",
    viewer_role: "handler",
    ...overrides,
  };
}

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onError = vi.fn();
  render(
    <QueryClientProvider client={queryClient}>
      <FeedbackCasesPanel token="token" workspaceId="workspace" onError={onError} onNotice={vi.fn()} />
    </QueryClientProvider>,
  );
  return { onError };
}

describe("FeedbackCasesPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.listWorkspaceMembers.mockResolvedValue([
      { user_id: "owner", email: "owner@example.com", display_name: "Owner", role: "owner" },
      { user_id: "member", email: "member@example.com", display_name: "Member", role: "member" },
    ]);
  });

  it("shows only the reported turn and blocks resolving until the regression passed", async () => {
    api.listFeedbackCases.mockResolvedValue([feedbackCase()]);
    renderPanel();

    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    const detail = screen.getByRole("article", { name: "受理单详情" });
    expect(detail).toHaveTextContent("VPN 首次接入需要哪些步骤？");
    expect(detail).toHaveTextContent("知识库暂未覆盖该问题。");
    expect(detail).toHaveTextContent("手册第 3 节有写");
    expect(screen.getByText(/修复文档未被引用/)).toBeInTheDocument();
    // A failed regression cannot be closed as resolved from the UI either.
    expect(screen.getByRole("button", { name: "标记已解决并回告" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "退回处理中" })).toBeEnabled();
    // Only owners/admins are offered as assignees.
    const assignee = screen.getByLabelText("负责人");
    expect(assignee).toHaveTextContent("Owner");
    expect(assignee).not.toHaveTextContent("Member");
  });

  it("resolves with the reply once the regression passed", async () => {
    const passed = feedbackCase({ regression_status: "passed", regression_detail: { mode: "answer", verification_status: "supported", linked_version_cited: true } });
    api.listFeedbackCases.mockResolvedValue([passed]);
    api.transitionFeedbackCase.mockResolvedValue({ ...passed, status: "resolved" });
    renderPanel();

    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    fireEvent.change(screen.getByLabelText("给报告人的回告"), { target: { value: "已补充手册第 3 节，重新提问即可。" } });
    const resolve = screen.getByRole("button", { name: "标记已解决并回告" });
    expect(resolve).toBeEnabled();
    fireEvent.click(resolve);

    await waitFor(() => expect(api.transitionFeedbackCase).toHaveBeenCalledWith("token", "case-1", {
      status: "resolved",
      reason: "",
      user_visible_reply: "已补充手册第 3 节，重新提问即可。",
    }));
  });

  it("refuses to dismiss without a reason and sends it when given", async () => {
    const open = feedbackCase({ status: "open", regression_status: "not_run", regression_detail: null, regression_at: null });
    api.listFeedbackCases.mockResolvedValue([open]);
    api.transitionFeedbackCase.mockResolvedValue({ ...open, status: "dismissed" });
    const { onError } = renderPanel();

    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    fireEvent.click(screen.getByRole("button", { name: "驳回" }));
    expect(onError).toHaveBeenCalledWith("驳回必须填写原因。");
    expect(api.transitionFeedbackCase).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("驳回原因"), { target: { value: "重复报告" } });
    fireEvent.click(screen.getByRole("button", { name: "驳回" }));
    await waitFor(() => expect(api.transitionFeedbackCase).toHaveBeenCalledWith("token", "case-1", { status: "dismissed", reason: "重复报告" }));
  });

  it("saves only the fields that changed and keeps unsaved edits across refetches", async () => {
    const parked = feedbackCase({ status: "regression_failed" });
    api.listFeedbackCases.mockResolvedValue([parked]);
    api.updateFeedbackCase.mockResolvedValue(parked);
    api.runFeedbackCaseRegression.mockResolvedValue(parked);
    renderPanel();

    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    fireEvent.change(screen.getByLabelText("处理备注（内部）"), { target: { value: "已联系文档负责人" } });
    // A refetch triggered by another action must not wipe the unsaved note.
    fireEvent.click(screen.getByRole("button", { name: "用回归问题回归" }));
    await waitFor(() => expect(api.runFeedbackCaseRegression).toHaveBeenCalled());
    expect(screen.getByLabelText("处理备注（内部）")).toHaveValue("已联系文档负责人");

    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    await waitFor(() => expect(api.updateFeedbackCase).toHaveBeenCalledWith("token", "case-1", { handler_note: "已联系文档负责人" }));
    // A parked case can still be dismissed with a reason.
    expect(screen.getByRole("button", { name: "驳回" })).toBeEnabled();
  });

  it("asks for a standalone question before a follow-up can be regressed", async () => {
    const followUp = feedbackCase({
      question_text: "那海外呢？",
      regression_question: "",
      regression_question_source: "needs_completion",
      status: "in_progress",
      regression_status: "not_run",
      regression_detail: null,
    });
    api.listFeedbackCases.mockResolvedValue([followUp]);
    api.updateFeedbackCase.mockResolvedValue(followUp);
    renderPanel();

    fireEvent.click(await screen.findByRole("button", { name: /那海外呢/ }));
    expect(screen.getByText(/回归问题（待补全）/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "用回归问题回归" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "只检索不生成" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "转为评测问题" })).toBeDisabled();

    fireEvent.change(screen.getByLabelText("回归问题"), { target: { value: " 海外出差的住宿报销标准是什么？ " } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    await waitFor(() => expect(api.updateFeedbackCase).toHaveBeenCalledWith("token", "case-1", {
      regression_question: "海外出差的住宿报销标准是什么？",
    }));
  });

  it("flags a resolved case whose fix document changed afterwards", async () => {
    api.listFeedbackCases.mockResolvedValue([
      feedbackCase({ status: "resolved", regression_status: "passed", fix_changed_reason: "superseded", fix_changed_at: "2026-09-23T08:00:00Z" }),
    ]);
    renderPanel();

    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    expect(screen.getByText("修复内容已变更")).toBeInTheDocument();
    expect(screen.getByText(/修复文档已发布新版本/)).toHaveTextContent("不会自动重开");
  });

  it("keeps knowledge-base owners read only", async () => {
    api.listFeedbackCases.mockResolvedValue([feedbackCase({ viewer_role: "kb_owner" })]);
    renderPanel();

    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    expect(screen.getByText("知识库 owner 只读视图")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "保存" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "用回归问题回归" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("给报告人的回告")).not.toBeInTheDocument();
  });

  it("disappears quietly for members who may not see the queue", async () => {
    api.listFeedbackCases.mockRejectedValue(new ApiError("只有工作区 owner/admin 可以查看", 403, "feedback_case_access_denied"));
    renderPanel();

    await waitFor(() => expect(api.listFeedbackCases).toHaveBeenCalled());
    expect(screen.queryByText("反馈受理")).not.toBeInTheDocument();
  });

  it("shows the reported answer's execution record to handlers", async () => {
    api.listFeedbackCases.mockResolvedValue([feedbackCase()]);
    api.getFeedbackCaseTrace.mockResolvedValue({
      message_id: "message-1", trace_version: 1, created_at: "2026-09-22T07:00:00Z", expires_at: "2026-10-22T07:00:00Z",
      trace: {
        trace_version: 1, route: "simple", path: "refused",
        question: { planned: "联系 [EMAIL_1] 开通 VPN", resolution: "original" },
        retrieval: [{ round: "initial", queries: ["联系 [EMAIL_1] 开通 VPN"], candidates: [
          { rank: 1, chunk_id: "chunk-abcdef12", document_id: "d", version_id: "v", query_ranks: { "0": 1 },
            vector_score: 0.8123, keyword_score: null, fusion_score: 0.03, rerank_score: 0, neighbor_of: null },
        ] }],
        context: { packed: [], dropped: [{ chunk_id: "chunk-abcdef12", reason: "prompt_budget" }] },
        verification: { status: "unsupported", reason: "context_budget_exhausted", coverage: null, mode: "not_run",
          degraded_reason: "context_budget_exhausted", claims_total: 0, claims_supported: 0, claims: [],
          removed_claim_sha256: [], cited_chunk_ids: [] },
        calls: { model_calls: 1, call_limit: 7, by_purpose: { embedding: 1 }, corrections: 0 },
      },
    });
    renderPanel();

    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    fireEvent.click(screen.getByRole("button", { name: "查看执行记录" }));

    const record = await screen.findByRole("region", { name: "执行记录" });
    expect(api.getFeedbackCaseTrace).toHaveBeenCalledWith("token", "case-1");
    expect(record).toHaveTextContent("联系 [EMAIL_1] 开通 VPN");
    expect(record).toHaveTextContent("未装入 1 个（超出提示词预算 1）");
    expect(record).toHaveTextContent("1/7（embedding 1）");
    expect(record).toHaveTextContent("#1 chunk-ab · 向量 0.812");
  });

  it("explains a missing execution record", async () => {
    api.listFeedbackCases.mockResolvedValue([feedbackCase()]);
    api.getFeedbackCaseTrace.mockRejectedValue(new ApiError("not found", 404, "message_trace_not_found"));
    renderPanel();

    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    fireEvent.click(screen.getByRole("button", { name: "查看执行记录" }));
    expect(await screen.findByText(/这条回答没有执行记录/)).toBeInTheDocument();
  });

  it("does not offer the execution record to a knowledge base owner's read-only view", async () => {
    api.listFeedbackCases.mockResolvedValue([feedbackCase({ viewer_role: "kb_owner" })]);
    renderPanel();

    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    expect(screen.queryByRole("button", { name: "查看执行记录" })).not.toBeInTheDocument();
  });
});
