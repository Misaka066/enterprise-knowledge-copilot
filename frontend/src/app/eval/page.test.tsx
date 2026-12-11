vi.mock('@/components/unsaved-changes-provider', () => ({
  useUnsavedChanges: () => ({ confirmNavigation: () => true }),
  useUnsavedChangesOwner: () => undefined,
}));
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { EvalQuestion } from "@/lib/api/types";

const api = vi.hoisted(() => ({
  createEvalQuestion: vi.fn(),
  deleteEvalQuestion: vi.fn(),
  listEvalQuestions: vi.fn(),
  listEvalRuns: vi.fn(),
  runEval: vi.fn(),
  updateEvalQuestion: vi.fn(),
  getExperienceMetrics: vi.fn(),
  listKnowledgeBases: vi.fn(),
  listDocuments: vi.fn(),
  searchParams: new URLSearchParams(),
}));

vi.mock("next/navigation", () => ({
  useSearchParams: () => api.searchParams,
}));

vi.mock("@/lib/api/domains/eval", () => ({
  createEvalQuestion: api.createEvalQuestion,
  deleteEvalQuestion: api.deleteEvalQuestion,
  listEvalQuestions: api.listEvalQuestions,
  listEvalRuns: api.listEvalRuns,
  runEval: api.runEval,
  updateEvalQuestion: api.updateEvalQuestion,
  getExperienceMetrics: api.getExperienceMetrics,
}));
vi.mock("@/lib/api/domains/documents", () => ({ listDocuments: api.listDocuments }));
vi.mock("@/lib/api/domains/knowledge-bases", () => ({ listKnowledgeBases: api.listKnowledgeBases }));
vi.mock("@/components/app-session-provider", () => ({
  useAppSession: () => ({
    status: "authenticated",
    token: "token",
    user: { id: "user", role: "user" },
    currentWorkspaceId: "workspace-1",
    currentWorkspace: { id: "workspace-1", name: "Demo", current_user_role: "owner" },
  }),
}));

import EvalPage from "./page";

const question: EvalQuestion = {
  id: "question-1",
  knowledge_base_id: "kb-1",
  question: "VPN 高优先级响应时间是多少？",
  expected_doc_id: null,
  expected_chunk_ids: ["chunk-1"],
  expected_answer: "15 分钟",
  created_at: "2026-07-16T00:00:00Z",
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((nextResolve) => { resolve = nextResolve; });
  return { promise, resolve };
}

describe("EvalPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.searchParams = new URLSearchParams("mode=legacy");
    api.listKnowledgeBases.mockResolvedValue([{ id: "kb-1", name: "IT", workspace_name: "Demo" }]);
    api.listEvalQuestions.mockResolvedValue([question]);
    api.listEvalRuns.mockResolvedValue([]);
    api.deleteEvalQuestion.mockResolvedValue(undefined);
    api.getExperienceMetrics.mockRejectedValue(new Error("metrics unavailable"));
  });

  it("pins the applicability day for a run and shows the day a run used", async () => {
    const run = {
      id: "run-1", knowledge_base_id: "kb-1", config: { business_date: "2026-09-01" }, recall_at_k: 1, hit_at_k: 1,
      ndcg_at_k: 1, mrr: 1, citation_accuracy: null, faithfulness: null, avg_latency_ms: 1, total_cost: null,
      detail: null, status: "completed", suite_name: "kb-live", dataset_version: "kb-live-v1", dataset_hash: null,
      candidate_provider: null, candidate_model: null, judge_provider: null, judge_model: null, metrics: null,
      comparison: null, gate: null, baseline_run_id: null, failure_reason: null, answer_correctness: null,
      tool_selection_accuracy: null, approval_safety_rate: null, p50_latency_ms: null, p95_latency_ms: null,
      p99_latency_ms: null, created_at: "2026-09-23T00:00:00Z",
    };
    api.runEval.mockResolvedValue(run);
    render(<EvalPage />);
    await screen.findByText(question.question);

    fireEvent.change(screen.getByLabelText("适用期判断日（可选）"), { target: { value: "2026-09-01" } });
    fireEvent.click(screen.getByRole("button", { name: "运行评测" }));

    await waitFor(() => expect(api.runEval).toHaveBeenCalledWith(
      "token",
      "kb-1",
      expect.objectContaining({ business_date: "2026-09-01" }),
      expect.any(AbortSignal),
    ));
    expect(await screen.findByText("适用期按 2026-09-01 判断")).toBeInTheDocument();
  });

  it("requires confirmation before deleting an evaluation question", async () => {
    render(<EvalPage />);
    await screen.findByText(question.question);

    fireEvent.click(screen.getByRole("button", { name: "删除" }));
    expect(api.deleteEvalQuestion).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "确认删除问题" }));

    await waitFor(() => expect(api.deleteEvalQuestion).toHaveBeenCalledWith(
      "token",
      question.id,
      expect.any(AbortSignal),
    ));
    expect(screen.getByText("评测问题已删除")).toBeInTheDocument();
  });

  it("does not let a late response from the previous KB replace current questions", async () => {
    const oldQuestion = { ...question, id: "old-question", question: "旧知识库问题" };
    const nextQuestion = { ...question, id: "next-question", question: "新知识库问题" };
    const oldQuestions = deferred<EvalQuestion[]>();
    api.listKnowledgeBases.mockResolvedValue([
      { id: "kb-1", name: "旧知识库", workspace_name: "Demo" },
      { id: "kb-2", name: "新知识库", workspace_name: "Demo" },
    ]);
    api.listEvalQuestions.mockImplementation((_token: string, kbId: string) => (
      kbId === "kb-1" ? oldQuestions.promise : Promise.resolve([nextQuestion])
    ));
    api.listEvalRuns.mockResolvedValue([]);
    render(<EvalPage />);
    const select = await screen.findByRole("combobox", { name: "知识库" });
    fireEvent.change(select, { target: { value: "kb-2" } });
    expect(await screen.findByText(nextQuestion.question)).toBeInTheDocument();

    oldQuestions.resolve([oldQuestion]);
    await waitFor(() => expect(screen.queryByText(oldQuestion.question)).not.toBeInTheDocument());
    expect(screen.getByText(nextQuestion.question)).toBeInTheDocument();
  });

  it("selects the requested KB when it belongs to the current workspace list", async () => {
    const requestedQuestion = { ...question, id: "requested-question", knowledge_base_id: "kb-2", question: "目标知识库问题" };
    api.searchParams = new URLSearchParams("kb=kb-2&mode=legacy");
    api.listKnowledgeBases.mockResolvedValue([
      { id: "kb-1", name: "默认知识库", workspace_name: "Demo" },
      { id: "kb-2", name: "目标知识库", workspace_name: "Demo" },
    ]);
    api.listEvalQuestions.mockImplementation((_token: string, kbId: string) => (
      kbId === "kb-2" ? Promise.resolve([requestedQuestion]) : Promise.resolve([])
    ));

    render(<EvalPage />);

    const select = await screen.findByRole("combobox", { name: "知识库" });
    expect(select).toHaveValue("kb-2");
    expect(await screen.findByText(requestedQuestion.question)).toBeInTheDocument();
  });

  it("marks chunk-id questions and replaces them with a document anchor", async () => {
    api.listDocuments.mockResolvedValue([{ id: "doc-1", filename: "VPN 手册.md" }]);
    api.updateEvalQuestion.mockImplementation(async (_token: string, id: string, payload: Record<string, unknown>) => ({
      ...question, id, expected_chunk_ids: null, ...payload,
    }));
    render(<EvalPage />);
    await screen.findByText(question.question);
    expect(screen.getByText("1 个片段 ID（重建索引后失效）")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "补标注" }));
    expect(await screen.findByText(/重建索引后会失效。保存原文锚点后/)).toBeInTheDocument();
    await screen.findByRole("option", { name: "VPN 手册.md" });
    fireEvent.change(screen.getByLabelText("证据文档"), { target: { value: "doc-1" } });
    fireEvent.change(screen.getByLabelText("原文摘录"), { target: { value: " 高优先级 15 分钟内响应 " } });
    fireEvent.click(screen.getByRole("button", { name: "添加锚点" }));
    fireEvent.click(screen.getByRole("button", { name: "保存标注" }));

    await waitFor(() => expect(api.updateEvalQuestion).toHaveBeenCalledWith("token", question.id, {
      evidence_anchors: [{ document_id: "doc-1", quote: "高优先级 15 分钟内响应" }],
      expected_answer: "15 分钟",
    }));
    expect(await screen.findByText("1 个原文锚点")).toBeInTheDocument();
  });

  it("explains unscorable questions, pre-publish runs and changed knowledge in run details", async () => {
    const run = {
      id: "run-2", knowledge_base_id: "kb-1", recall_at_k: 1, hit_at_k: 1, ndcg_at_k: 1, mrr: 1,
      citation_accuracy: null, faithfulness: null, avg_latency_ms: 1, total_cost: null, status: "completed",
      suite_name: "kb-live", dataset_version: "kb-live-v1", dataset_hash: null, candidate_provider: null,
      candidate_model: null, judge_provider: null, judge_model: null, metrics: null, gate: null,
      baseline_run_id: "run-1", failure_reason: null, answer_correctness: null, tool_selection_accuracy: null,
      approval_safety_rate: null, p50_latency_ms: null, p95_latency_ms: null, p99_latency_ms: null,
      created_at: "2026-09-24T00:00:00Z",
      config: { preview: true, preview_version_ids: ["v2"] },
      detail: { scoring_coverage: { questions: 3, scored: 1, unscorable: 1, unannotated: 1,
        unscorable_reasons: { legacy_chunk_ids_not_served: 1 } } },
      comparison: { baseline_available: true, deltas: { recall_at_k: 0.5 }, knowledge_changed: true },
    };
    api.listEvalRuns.mockResolvedValue([run]);
    render(<EvalPage />);
    await screen.findByText(question.question);
    fireEvent.click(screen.getByRole("tab", { name: "运行记录" }));
    expect(await screen.findByText("发布前评测")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "详情" }));

    expect(await screen.findByText(/计分 1\/3 题；无法计分 1 题（参考片段已被重建或替换 1）；待补标注 1 题/)).toBeInTheDocument();
    expect(screen.getByText(/待发布版本替换了当前版本/)).toBeInTheDocument();
    expect(screen.getByText(/差异反映知识变化，不按质量回归处理/)).toBeInTheDocument();
    expect(screen.getByText("+0.500")).toBeInTheDocument();
  });

  it("defaults to the versioned evaluation pipeline when mode param is omitted", async () => {
    api.searchParams = new URLSearchParams();
    render(<EvalPage />);
    const platformTab = await screen.findByRole("button", { name: "版本化评测流水线" });
    expect(platformTab).toHaveAttribute("aria-current", "page");
  });
});
