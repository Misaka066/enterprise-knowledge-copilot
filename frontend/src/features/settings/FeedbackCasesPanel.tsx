"use client";

import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input, Select, Textarea } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status-badge";
import {
  createFeedbackCaseEvalQuestion,
  listFeedbackCases,
  runFeedbackCaseRegression,
  transitionFeedbackCase,
  updateFeedbackCase,
} from "@/lib/api/domains/feedback-cases";
import { listWorkspaceMembers } from "@/lib/api/domains/workspaces";
import { MessageTraceSummary } from "./message-trace-summary";
import { ApiError } from "@/lib/api/transport";
import type {
  FeedbackCase,
  FeedbackCaseCategory,
  FeedbackCaseStatus,
  FixChangedReason,
  RegressionQuestionSource,
  WorkspaceMember,
} from "@/lib/api/types";

export const statusLabels: Record<FeedbackCaseStatus, string> = {
  open: "已受理",
  triaged: "已分类",
  in_progress: "处理中",
  fixed: "已修复，待回归",
  regression_failed: "回归失败",
  resolved: "已解决",
  dismissed: "已驳回",
};

const statusVariants: Record<FeedbackCaseStatus, "success" | "warning" | "error" | "info" | "neutral" | "brand"> = {
  open: "warning",
  triaged: "info",
  in_progress: "brand",
  fixed: "info",
  regression_failed: "error",
  resolved: "success",
  dismissed: "neutral",
};

export const categoryLabels: Record<FeedbackCaseCategory, string> = {
  "": "未分类",
  missing_knowledge: "资料缺失",
  wrong_answer: "答案错误",
  retrieval_miss: "检索未命中",
  wrong_refusal: "误拒答",
  system_failure: "系统故障",
  other: "其他",
};

const regressionLabels: Record<FeedbackCase["regression_status"], string> = {
  not_run: "未回归",
  pending: "检索层已命中，待完整回归",
  passed: "回归通过",
  failed: "回归失败",
};

const questionSourceLabels: Record<RegressionQuestionSource, string> = {
  original: "用户原话",
  standalone: "系统改写的独立问题",
  manual: "处理人补全",
  needs_completion: "待补全",
};

const fixChangedLabels: Record<FixChangedReason, string> = {
  superseded: "修复文档已发布新版本",
  applicability_changed: "修复文档的适用期或替代关系已变更",
  deleted: "修复文档已删除",
};

const reasonLabels: Record<string, string> = {
  wrong_refusal: "知识库里应该有相关资料",
  missing_knowledge: "资料确实缺失",
  partial_answer: "只回答了一部分",
  system_error: "处理失败，仍需要答案",
  not_useful: "评价为没解决",
  low_quality_score: "线上抽检：独立打分偏低",
};

const caseErrorMessages: Record<string, string> = {
  regression_required: "回归尚未通过，不能标记为已解决。",
  invalid_transition: "受理单当前状态不能进入该状态。",
  dismiss_reason_required: "驳回必须填写原因。",
  regression_scope_unavailable: "报告时的知识库已不可用，无法回归。",
  regression_not_allowed: "已解决或已驳回的受理单不能再回归。",
  linked_version_not_in_workspace: "关联的文档版本不属于该工作区。",
  assignee_not_eligible: "负责人必须是工作区 owner/admin 或平台管理员。",
  workspace_budget_circuit_open: "工作区模型预算当前不可用于回归。",
  idempotency_key_reused: "上一次流转尚未完成或键被重复使用，请刷新后重试。",
  case_closed: "已解决或已驳回的受理单不能再修改类别、负责人、关联版本或回归问题。",
  regression_question_needs_completion: "被反馈的是追问，请先补全回归问题。",
  invalid_regression_question: "回归问题不能为空，且不超过 2000 字。",
  fix_link_required: "关联的修复文档已被删除，请重新关联修复版本后再回归。",
  knowledge_base_access_denied: "你没有该知识库的访问权限，无法对它回归或加入评测。",
  ai_consume_permission_required: "回归会调用模型，需要该知识库的 AI 消费权限。",
};

function friendlyError(reason: unknown, fallback: string): string {
  const code = reason instanceof ApiError ? reason.code ?? "" : "";
  const message = reason instanceof Error ? reason.message : "";
  return caseErrorMessages[code] ?? (message || fallback);
}

type Props = {
  token: string;
  workspaceId: string;
  onError: (message: string) => void;
  onNotice: (message: string) => void;
};

export function FeedbackCasesPanel({ token, workspaceId, onError, onNotice }: Props) {
  const queryClient = useQueryClient();
  const [statusFilter, setStatusFilter] = useState<string>("");
  const [selectedId, setSelectedId] = useState<string>("");
  const casesQuery = useQuery({
    queryKey: ["workspace", "feedback-cases", workspaceId, statusFilter],
    queryFn: () => listFeedbackCases(token, workspaceId, statusFilter ? { status: statusFilter } : {}),
    enabled: Boolean(token && workspaceId),
    retry: false,
  });
  const membersQuery = useQuery({
    queryKey: ["workspace", "members", workspaceId],
    queryFn: () => listWorkspaceMembers(token, workspaceId),
    enabled: Boolean(token && workspaceId),
    retry: false,
  });
  const cases = useMemo(() => casesQuery.data ?? [], [casesQuery.data]);
  const selected = cases.find((item) => item.id === selectedId) ?? null;

  async function refresh() {
    await queryClient.invalidateQueries({ queryKey: ["workspace", "feedback-cases", workspaceId] });
  }

  if (casesQuery.isLoading) return <Skeleton className="h-40 w-full" />;
  if (casesQuery.error) {
    // Plain members have no queue to see; the section simply stays absent.
    if (casesQuery.error instanceof ApiError && casesQuery.error.status === 403) return null;
    const message = casesQuery.error instanceof Error ? casesQuery.error.message : "";
    return <Alert variant="error">{message || "反馈受理列表加载失败"}</Alert>;
  }

  return (
    <section aria-labelledby="feedback-cases-heading" className="min-w-0 space-y-4">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h2 id="feedback-cases-heading" className="text-base font-semibold text-slate-950">反馈受理</h2>
          <p className="mt-1 text-sm text-slate-600">用户报告的未解决问题。受理人只看到被报告的那一轮问答，看不到整段会话；回归通过后才能标记已解决，报告人会在会话里看到回告。</p>
        </div>
        <Select label="状态" containerClassName="w-full sm:w-44" value={statusFilter} onChange={(event) => { setStatusFilter(event.target.value); setSelectedId(""); }}>
          <option value="">全部</option>
          {(Object.keys(statusLabels) as FeedbackCaseStatus[]).map((status) => <option key={status} value={status}>{statusLabels[status]}</option>)}
        </Select>
      </div>
      {cases.length === 0 ? <p className="rounded-lg border border-slate-200 bg-white py-6 text-center text-sm text-slate-500">没有符合条件的受理单。</p> : (
        <div className="space-y-4">
          <ul aria-label="受理单列表" className="divide-y divide-slate-200 overflow-hidden rounded-lg border border-slate-200 bg-white">
            {cases.map((item) => (
              <li key={item.id}>
                <button type="button" onClick={() => setSelectedId(item.id)} className={`flex w-full min-w-0 flex-col gap-1 px-4 py-3 text-left transition-colors [overflow-wrap:anywhere] focus-visible:-outline-offset-2 ${item.id === selectedId ? "bg-brand-50/80" : "hover:bg-slate-50"}`}>
                  <span className="flex flex-wrap items-center justify-between gap-2"><StatusBadge variant={statusVariants[item.status]}>{statusLabels[item.status]}</StatusBadge><span className="text-xs text-slate-500">{categoryLabels[item.category] ?? item.category}</span></span>
                  <span className="line-clamp-2 text-sm text-slate-950">{item.question_text || "（问题不可用）"}</span>
                  <span className="text-xs text-slate-500">{reasonLabels[item.reporter_reason] ?? item.reporter_reason} · {new Date(item.created_at).toLocaleString("zh-CN")}</span>
                </button>
              </li>
            ))}
          </ul>
          {selected ? (
            <FeedbackCaseDetail
              key={selected.id}
              token={token}
              feedbackCase={selected}
              members={membersQuery.data ?? []}
              onChanged={refresh}
              onError={onError}
              onNotice={onNotice}
            />
          ) : <p className="text-sm text-slate-500">选择一条受理单查看详情。</p>}
        </div>
      )}
    </section>
  );
}

// Mirrors backend TRANSITIONS: every open status has a reasoned exit (驳回).
const transitionActions: Record<FeedbackCaseStatus, Array<{ status: FeedbackCaseStatus; label: string }>> = {
  open: [{ status: "triaged", label: "标记已分类" }, { status: "in_progress", label: "开始处理" }, { status: "dismissed", label: "驳回" }],
  triaged: [{ status: "in_progress", label: "开始处理" }, { status: "dismissed", label: "驳回" }],
  in_progress: [{ status: "fixed", label: "标记已修复" }, { status: "dismissed", label: "驳回" }],
  fixed: [{ status: "resolved", label: "标记已解决并回告" }, { status: "in_progress", label: "退回处理中" }, { status: "dismissed", label: "驳回" }],
  regression_failed: [{ status: "in_progress", label: "退回处理中" }, { status: "dismissed", label: "驳回" }],
  resolved: [],
  dismissed: [],
};

function FeedbackCaseDetail({ token, feedbackCase, members, onChanged, onError, onNotice }: {
  token: string;
  feedbackCase: FeedbackCase;
  members: WorkspaceMember[];
  onChanged: () => Promise<void>;
  onError: (message: string) => void;
  onNotice: (message: string) => void;
}) {
  const readOnly = feedbackCase.viewer_role !== "handler";
  const [category, setCategory] = useState<FeedbackCaseCategory>(feedbackCase.category);
  const [assignee, setAssignee] = useState(feedbackCase.assignee_id ?? "");
  const [linkedVersion, setLinkedVersion] = useState(feedbackCase.linked_document_version_id ?? "");
  const [regressionQuestion, setRegressionQuestion] = useState(feedbackCase.regression_question);
  const [note, setNote] = useState(feedbackCase.handler_note);
  const [reply, setReply] = useState(feedbackCase.user_visible_reply);
  const [dismissReason, setDismissReason] = useState("");
  const [busy, setBusy] = useState("");
  // The component is keyed by case id, so local edits start from the loaded
  // case and survive the refetches that every action triggers.

  const handlers = members.filter((member) => member.role === "owner" || member.role === "admin");
  const canResolve = feedbackCase.regression_status === "passed";
  const needsQuestion = feedbackCase.regression_question_source === "needs_completion";

  async function run(label: string, action: () => Promise<unknown>, success: string) {
    setBusy(label);
    onError("");
    try {
      await action();
      onNotice(success);
      await onChanged();
    } catch (reason) {
      onError(friendlyError(reason, `${label}失败`));
    } finally {
      setBusy("");
    }
  }

  const closed = feedbackCase.status === "resolved" || feedbackCase.status === "dismissed";

  function save() {
    // Only what changed: an unchanged field is neither re-validated (a since
    // demoted assignee) nor re-audited.
    const payload: Parameters<typeof updateFeedbackCase>[2] = {};
    if (!closed && category !== feedbackCase.category) payload.category = category;
    if (!closed && (assignee || null) !== feedbackCase.assignee_id) payload.assignee_id = assignee || null;
    if (!closed && (linkedVersion.trim() || null) !== feedbackCase.linked_document_version_id) payload.linked_document_version_id = linkedVersion.trim() || null;
    if (!closed && regressionQuestion.trim() && regressionQuestion.trim() !== feedbackCase.regression_question) payload.regression_question = regressionQuestion.trim();
    if (note !== feedbackCase.handler_note) payload.handler_note = note;
    if (reply !== feedbackCase.user_visible_reply) payload.user_visible_reply = reply;
    if (Object.keys(payload).length === 0) {
      onNotice("没有需要保存的改动。");
      return Promise.resolve();
    }
    return run("保存", () => updateFeedbackCase(token, feedbackCase.id, payload), "受理单已保存。");
  }

  function transition(status: FeedbackCaseStatus) {
    if (status === "dismissed" && !dismissReason.trim()) {
      onError("驳回必须填写原因。");
      return Promise.resolve();
    }
    return run(
      "状态流转",
      () => transitionFeedbackCase(token, feedbackCase.id, {
        status,
        reason: status === "dismissed" ? dismissReason.trim() : "",
        ...(status === "resolved" && reply.trim() ? { user_visible_reply: reply.trim() } : {}),
      }),
      `受理单已进入「${statusLabels[status]}」。`,
    );
  }

  const detail = feedbackCase.regression_detail as { verification_status?: string; linked_version_cited?: boolean; linked_version_hit?: boolean; candidate_count?: number } | null;
  const regressionBlocked = Boolean(busy) || closed || needsQuestion;

  return (
    <article aria-label="受理单详情" className="min-w-0 space-y-5 [overflow-wrap:anywhere]">
      <header className="flex flex-wrap items-center gap-2">
        <StatusBadge variant={statusVariants[feedbackCase.status]}>{statusLabels[feedbackCase.status]}</StatusBadge>
        <StatusBadge variant={feedbackCase.regression_status === "passed" ? "success" : feedbackCase.regression_status === "failed" ? "error" : "neutral"}>{regressionLabels[feedbackCase.regression_status]}</StatusBadge>
        {feedbackCase.fix_changed_reason ? <StatusBadge variant="warning">修复内容已变更</StatusBadge> : null}
        {readOnly ? <span className="text-xs text-slate-500">知识库 owner 只读视图</span> : null}
      </header>
      {feedbackCase.fix_changed_reason ? <p className="text-xs text-slate-600">{fixChangedLabels[feedbackCase.fix_changed_reason]}{feedbackCase.fix_changed_at ? `（${new Date(feedbackCase.fix_changed_at).toLocaleString("zh-CN")}）` : ""}{feedbackCase.status === "resolved" ? "。受理单不会自动重开，如需复核请重新处理。" : "，之前的回归结果已清空，需要重新回归。"}</p> : null}

      <section className="space-y-2 rounded-lg border border-slate-200 bg-white p-4">
        <h3 className="text-sm font-semibold text-slate-950">被报告的一轮</h3>
        <p className="text-xs text-slate-500">报告原因：{reasonLabels[feedbackCase.reporter_reason] ?? feedbackCase.reporter_reason}{feedbackCase.reporter_comment ? ` · ${feedbackCase.reporter_comment}` : ""}</p>
        <dl className="space-y-2 text-sm">
          <div><dt className="text-xs text-slate-600">用户问题</dt><dd className="whitespace-pre-wrap text-slate-950">{feedbackCase.question_text || "（不可用）"}</dd></div>
          <div><dt className="text-xs text-slate-600">回归问题（{questionSourceLabels[feedbackCase.regression_question_source] ?? feedbackCase.regression_question_source}）</dt><dd className="whitespace-pre-wrap text-slate-950">{needsQuestion ? "被反馈的是追问，原话离开上下文无法单独回归，需要处理人补全。" : feedbackCase.regression_question}</dd></div>
          <div><dt className="text-xs text-slate-600">系统回答（核验：{feedbackCase.verification_status ?? "未核验"}{feedbackCase.verification_reason ? ` / ${feedbackCase.verification_reason}` : ""}）</dt><dd className="whitespace-pre-wrap text-slate-800">{feedbackCase.answer_text}</dd></div>
          <div><dt className="text-xs text-slate-600">引用来源（{feedbackCase.citations.length}）</dt><dd>{feedbackCase.citations.length === 0 ? <span className="text-slate-500">无引用</span> : <ul className="list-disc pl-5 text-slate-800">{feedbackCase.citations.map((citation, index) => <li key={`${citation.chunk_id ?? index}`}>{citation.filename || "（已删除文档）"} v{citation.version_no}{citation.page ? ` 第 ${citation.page} 页` : ""}{citation.heading_path ? ` · ${citation.heading_path}` : ""}</li>)}</ul>}</dd></div>
        </dl>
      </section>

      {!readOnly ? <MessageTraceSummary token={token} caseId={feedbackCase.id} /> : null}

      {detail ? <section className="rounded-lg border border-slate-200 bg-slate-50 p-4 text-sm"><h3 className="font-semibold text-slate-950">最近一次回归</h3><p className="mt-1 text-slate-700">{feedbackCase.regression_at ? new Date(feedbackCase.regression_at).toLocaleString("zh-CN") : ""}{detail.verification_status ? ` · 核验 ${detail.verification_status}` : ""}{detail.linked_version_cited !== undefined ? ` · 修复文档${detail.linked_version_cited ? "已被引用" : "未被引用"}` : ""}{detail.linked_version_hit !== undefined ? ` · 检索${detail.linked_version_hit ? "命中" : "未命中"}修复文档（${detail.candidate_count ?? 0} 个候选）` : ""}</p></section> : null}

      {!readOnly ? (
        <>
          <section className="grid gap-3 sm:grid-cols-2">
            <Select label="问题类别" value={category} disabled={closed} onChange={(event) => setCategory(event.target.value as FeedbackCaseCategory)}>
              {(Object.keys(categoryLabels) as FeedbackCaseCategory[]).map((value) => <option key={value || "none"} value={value}>{categoryLabels[value]}</option>)}
            </Select>
            <Select label="负责人" value={assignee} disabled={closed} onChange={(event) => setAssignee(event.target.value)}>
              <option value="">未指派</option>
              {handlers.map((member) => <option key={member.user_id} value={member.user_id}>{member.display_name || member.email}</option>)}
            </Select>
            <Input containerClassName="sm:col-span-2" label="修复文档版本编号（不低于此版本）" value={linkedVersion} disabled={closed} onChange={(event) => setLinkedVersion(event.target.value)} placeholder="发布修正版本后填入对应版本编号" helperText={`回归要求新答案引用该文档的此版本或更新版本${feedbackCase.linked_min_version_no ? `（当前下限 v${feedbackCase.linked_min_version_no}）` : ""}；更换版本会清空已有回归结果。`} />
            <Textarea containerClassName="sm:col-span-2" label="回归问题" value={regressionQuestion} disabled={closed} onChange={(event) => setRegressionQuestion(event.target.value)} rows={2} placeholder={needsQuestion ? "把追问补全成一句能单独提问的问题，例如“海外出差的住宿报销标准是什么？”" : undefined} helperText="回归和转为评测问题都用这句话单独提问，不带会话上下文；修改后会清空已有回归结果。" />
            <Textarea containerClassName="sm:col-span-2" label="处理备注（内部）" value={note} onChange={(event) => setNote(event.target.value)} rows={3} />
            <Textarea containerClassName="sm:col-span-2" label="给报告人的回告" value={reply} onChange={(event) => setReply(event.target.value)} rows={3} helperText="报告人会在自己的会话里看到这段话。" />
          </section>
          <div className="flex flex-wrap items-center gap-2">
            <Button type="button" size="sm" variant="secondary" disabled={Boolean(busy)} onClick={() => void save()}>保存</Button>
            <Button type="button" size="sm" variant="secondary" disabled={regressionBlocked} title={needsQuestion ? "先补全回归问题" : undefined} onClick={() => void run("回归", () => runFeedbackCaseRegression(token, feedbackCase.id, "answer"), "回归已完成。")}>用回归问题回归</Button>
            <Button type="button" size="sm" variant="secondary" disabled={regressionBlocked} onClick={() => void run("检索层回归", () => runFeedbackCaseRegression(token, feedbackCase.id, "retrieval"), "检索层回归已完成，标记已解决仍需完整回归通过。")}>只检索不生成</Button>
            <Button type="button" size="sm" variant="secondary" disabled={Boolean(busy) || needsQuestion || Boolean(feedbackCase.linked_eval_question_id)} onClick={() => void run("转为评测问题", () => createFeedbackCaseEvalQuestion(token, feedbackCase.id), "已加入待复核评测问题。")}>{feedbackCase.linked_eval_question_id ? "已转为评测问题" : "转为评测问题"}</Button>
          </div>
          {transitionActions[feedbackCase.status].length > 0 ? (
            <div className="space-y-2 border-t border-slate-200 pt-3">
              {transitionActions[feedbackCase.status].some((action) => action.status === "dismissed") ? <Input label="驳回原因" value={dismissReason} onChange={(event) => setDismissReason(event.target.value)} placeholder="例如：重复报告" /> : null}
              <div className="flex flex-wrap gap-2">
                {transitionActions[feedbackCase.status].map((action, actionIndex) => {
                  const blocked = action.status === "resolved" && !canResolve;
                  const variant = action.status === "dismissed"
                    ? "danger-ghost"
                    : actionIndex === 0
                      ? "primary"
                      : "secondary";
                  return <Button key={action.status} type="button" size="sm" variant={variant} disabled={Boolean(busy) || blocked} title={blocked ? "回归通过后才能标记已解决" : undefined} onClick={() => void transition(action.status)}>{action.label}</Button>;
                })}
              </div>
              {feedbackCase.status === "fixed" && !canResolve ? <p className="text-xs text-slate-600">回归通过后才能标记已解决；回归失败会自动进入「回归失败」。</p> : null}
            </div>
          ) : null}
        </>
      ) : null}
    </article>
  );
}
