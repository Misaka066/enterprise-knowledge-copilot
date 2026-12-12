import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { FeedbackCasesPanel } from "./FeedbackCasesPanel";
import { ApiError } from "@/lib/api/transport";
import type { FeedbackCase } from "@/lib/api/types";

const api = vi.hoisted(() => ({
  listKnowledgeBases: vi.fn(),
  listDocuments: vi.fn(),
  listDocumentVersions: vi.fn(),
  listFeedbackCases: vi.fn(),
  transitionFeedbackCase: vi.fn(),
  updateFeedbackCase: vi.fn(),
  runFeedbackCaseRegression: vi.fn(),
  createFeedbackCaseEvalQuestion: vi.fn(),
  getFeedbackCaseTrace: vi.fn(),
  listWorkspaceMembers: vi.fn(),
}));

vi.mock("@/lib/api/domains/knowledge-bases", () => ({ listKnowledgeBases: api.listKnowledgeBases }));
vi.mock("@/lib/api/domains/documents", () => ({
  listDocuments: api.listDocuments, listDocumentVersions: api.listDocumentVersions,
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
  const panel = (workspaceId: string) => (
    <QueryClientProvider client={queryClient}>
      <FeedbackCasesPanel token="token" workspaceId={workspaceId} onError={onError} onNotice={vi.fn()} />
    </QueryClientProvider>
  );
  const view = render(panel("workspace"));
  return { onError, switchWorkspace: (id: string) => view.rerender(panel(id)) };
}

describe("FeedbackCasesPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.listKnowledgeBases.mockResolvedValue([{ id: "kb-1", name: "IT", current_user_permission: "write" }]);
    api.listDocuments.mockResolvedValue([{ id: "document-1", filename: "VPN 手册" }]);
    api.listDocumentVersions.mockResolvedValue([{ id: "version-3", version_no: 3, is_current: true }]);
    api.listWorkspaceMembers.mockResolvedValue([
      { user_id: "owner", email: "owner@example.com", display_name: "Owner", role: "owner" },
      { user_id: "member", email: "member@example.com", display_name: "Member", role: "member" },
    ]);
  });

  it("reaches the 51st filtered case, protects unsaved edits and resets paging on filter changes", async () => {
    const rows = Array.from({ length: 51 }, (_, i) => feedbackCase({ id: String(i), question_text: `工单 ${i + 1}` }));
    api.listFeedbackCases.mockImplementation(async (_token, _workspace, { status, limit, offset }) =>
      status === "fixed" ? rows.slice(offset, offset + limit) : [feedbackCase()]);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    try {
      renderPanel();
      fireEvent.change(await screen.findByLabelText("状态"), { target: { value: "fixed" } });
      expect(await screen.findByText("工单 50")).toBeVisible();
      expect(screen.queryByText("工单 51")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "上一页" })).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "下一页" }));
      fireEvent.click(await screen.findByText("工单 51"));
      expect(api.listFeedbackCases).toHaveBeenLastCalledWith("token", "workspace",
        { status: "fixed", limit: 51, offset: 50 }, expect.any(AbortSignal));
      expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
      expect(screen.getByLabelText("状态")).toHaveValue("fixed");
      const note = screen.getByLabelText("处理备注（内部）");
      fireEvent.change(note, { target: { value: "未保存备注" } });
      fireEvent.click(screen.getByRole("button", { name: "上一页" }));
      fireEvent.change(screen.getByLabelText("状态"), { target: { value: "" } });
      expect(confirm).toHaveBeenCalledTimes(2);
      expect(screen.getByLabelText("处理备注（内部）")).toHaveValue("未保存备注");
      expect(screen.getByLabelText("状态")).toHaveValue("fixed");
      confirm.mockReturnValue(true);
      fireEvent.change(screen.getByLabelText("状态"), { target: { value: "" } });
      await screen.findByText("VPN 首次接入需要哪些步骤？");
      expect(screen.queryByRole("article", { name: "受理单详情" })).not.toBeInTheDocument();
      expect(api.listFeedbackCases).toHaveBeenLastCalledWith("token", "workspace",
        expect.objectContaining({ offset: 0 }), expect.any(AbortSignal));
    } finally {
      confirm.mockRestore();
    }
  });

  it("keeps a way back from an empty or failed later page and starts another workspace on page one", async () => {
    const rows = Array.from({ length: 51 }, (_, i) => feedbackCase({ id: String(i), question_text: `问题 ${i + 1}` }));
    api.listFeedbackCases.mockResolvedValueOnce(rows).mockRejectedValueOnce(new Error("暂时不可用"))
      .mockResolvedValueOnce([]).mockResolvedValueOnce(rows).mockResolvedValueOnce([rows[50]])
      .mockResolvedValue([feedbackCase({ workspace_id: "other" })]);
    const { switchWorkspace } = renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: "下一页" }));
    fireEvent.click(await screen.findByRole("button", { name: "重试加载受理单" }));
    expect(await screen.findByText(/本页已无受理单/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "上一页" }));
    await screen.findByText("问题 1");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    fireEvent.click(await screen.findByText("问题 51"));
    switchWorkspace("other");
    await screen.findByText("VPN 首次接入需要哪些步骤？");
    expect(screen.queryByRole("article", { name: "受理单详情" })).not.toBeInTheDocument();
    expect(api.listFeedbackCases).toHaveBeenLastCalledWith("token", "other",
      expect.objectContaining({ offset: 0 }), expect.any(AbortSignal));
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

  it("shows why previously passing evidence has expired after refresh", async () => {
    api.listFeedbackCases.mockResolvedValue([feedbackCase({
      regression_status: "not_run", regression_detail: { stale: true, stale_reason: "evidence_expired" },
    })]);
    renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    expect(screen.getByText(/原回归引用的制度已过期/)).toBeVisible();
    expect(screen.getByRole("button", { name: "标记已解决并回告" })).toBeDisabled();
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

  it("requires saving changed evidence before running or resolving", async () => {
    const row = feedbackCase({ regression_status: "passed" });
    api.listFeedbackCases.mockResolvedValue([row]);
    api.updateFeedbackCase.mockResolvedValue({ ...row, linked_document_version_id: "version-3" });
    renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    await screen.findByRole("option", { name: /v3 · 现行/ });
    fireEvent.change(screen.getByLabelText("修复版本下限"), { target: { value: "version-3" } });
    expect(screen.getByRole("button", { name: "标记已解决并回告" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "用回归问题回归" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "保存并回归" }));
    await waitFor(() => expect(api.runFeedbackCaseRegression).toHaveBeenCalledWith("token", row.id, "answer"));
    expect(api.updateFeedbackCase).toHaveBeenCalledWith("token", row.id, { linked_document_version_id: "version-3" });
    expect(api.updateFeedbackCase.mock.invocationCallOrder[0]).toBeLessThan(api.runFeedbackCaseRegression.mock.invocationCallOrder[0]);
  });

  it("clears chosenDoc when unlinking fix version so actions stay unlocked", async () => {
    let current = feedbackCase({ status: "fixed", regression_status: "passed" });
    const other = feedbackCase({ id: "case-2", question_text: "另一条工单" });
    api.listFeedbackCases.mockImplementation(async () => [current, other]);
    api.updateFeedbackCase.mockImplementation(async () => {
      current = {
        ...current,
        linked_document_id: null,
        linked_document_version_id: null,
        linked_min_version_no: null,
        linked_document_knowledge_base_id: null,
      };
      return current;
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    try {
      renderPanel();
      fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
      await screen.findByRole("option", { name: /v3 · 现行/ });
      fireEvent.change(screen.getByLabelText("修复版本下限"), { target: { value: "" } });
      fireEvent.click(screen.getByRole("button", { name: "保存" }));

      await waitFor(() => expect(api.updateFeedbackCase).toHaveBeenCalledWith("token", current.id, {
        linked_document_version_id: null,
      }));
      await waitFor(() => expect(screen.getByLabelText("修复文档")).toHaveValue(""));
      expect(screen.queryByText(/请选择修复版本，或清空文档选择/)).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "用回归问题回归" })).toBeEnabled();
      expect(screen.getByRole("button", { name: "标记已解决并回告" })).toBeEnabled();
      fireEvent.click(screen.getByRole("button", { name: /另一条工单/ }));
      expect(confirm).not.toHaveBeenCalled();
    } finally {
      confirm.mockRestore();
    }
  });

  it("opens a linked question in its actual knowledge base even for a multi-base case", async () => {
    api.listFeedbackCases.mockResolvedValue([feedbackCase({ scope_knowledge_base_ids: ["kb-1", "kb-2"],
      linked_eval_question_id: "question-9", linked_eval_knowledge_base_id: "kb-2" })]);
    renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: /VPN 首次接入需要哪些步骤/ }));
    expect(screen.getByRole("link", { name: "查看关联评测题" })).toHaveAttribute("href", "/eval?kb=kb-2&mode=legacy&question=question-9");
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
