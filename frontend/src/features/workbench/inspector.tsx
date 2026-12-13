"use client";

import { agentRunKey, agentRunOptions } from "./agent-run-query";

import Link from "next/link";
import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Drawer } from "@/components/ui/drawer";
import { Icon, IconButton } from "@/components/ui/icon";
import { StatusBadge } from "@/components/ui/status-badge";
import { useAppSession } from "@/components/app-session-provider";
import { agentErrorMessage, agentRunErrorMessage, agentStatusLabel, agentStatusVariant, agentToolLabel } from "@/lib/agent-status";
import { decideAgentApproval } from "@/lib/api/domains/agent-runs";
import { getCitationContext, getMessageTrace } from "@/lib/api/domains/chat";
import { ApiError } from "@/lib/api/transport";
import { TraceWaterfall, formatDurationMs } from "@/components/trace-waterfall";
import {
  applicabilityLabel,
  applicabilityLapsed,
  applicabilityPeriod,
  versionStatusText,
} from "@/features/workbench/evidence";
import type { AgentStep, Citation, Message } from "@/lib/api/types";

type InspectorTab = "citation" | "agent" | "trace";

const PRIORITY_LABELS: Record<string, string> = { low: "低", normal: "普通", high: "高", urgent: "紧急" };
const TICKET_STATUS_LABELS: Record<string, string> = { open: "打开", in_progress: "处理中", resolved: "已解决" };

function argumentText(value: unknown): string {
  if (value === null || value === undefined || value === "") return "（未提供）";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return JSON.stringify(value);
}

/**
 * U-03: the reviewer must see what the approved step will actually write.
 * Values come from the step's persisted, already-redacted arguments; the
 * backend executes the sealed payload derived from the same validated input.
 */
export function describePendingStep(step: AgentStep): Array<{ label: string; value: string; multiline?: boolean }> {
  const args = step.arguments ?? {};
  if (step.tool_name === "create_ticket") {
    const priority = argumentText(args.priority);
    return [
      { label: "操作", value: "创建工单" },
      { label: "标题", value: argumentText(args.summary) },
      { label: "描述", value: argumentText(args.description), multiline: true },
      { label: "优先级", value: PRIORITY_LABELS[priority] ?? priority },
    ];
  }
  if (step.tool_name === "update_ticket") {
    const status = args.status === undefined || args.status === null ? "" : argumentText(args.status);
    const comment = args.comment === undefined || args.comment === null ? "" : argumentText(args.comment);
    return [
      { label: "操作", value: "更新工单" },
      { label: "目标工单", value: argumentText(args.ticket_key) },
      { label: "状态变更", value: status ? (TICKET_STATUS_LABELS[status] ?? status) : "不变更" },
      { label: "追加备注", value: comment || "无", multiline: Boolean(comment) },
    ];
  }
  return [
    { label: "操作", value: agentToolLabel(step.tool_name) },
    ...Object.entries(args).map(([key, value]) => ({ label: key, value: argumentText(value) })),
  ];
}

function PendingStepDetail({ step }: { step: AgentStep }) {
  return (
    <dl className="mt-3 space-y-2 rounded-lg border border-amber-200 bg-white px-3 py-2" aria-label="待执行内容">
      <p className="text-xs font-medium text-slate-500">待执行内容（第 {step.sequence} 步 · {agentToolLabel(step.tool_name)}）</p>
      {describePendingStep(step).map((item) => (
        <div key={item.label} className="grid grid-cols-[5rem_1fr] gap-2 text-sm">
          <dt className="text-slate-500">{item.label}</dt>
          <dd className={`min-w-0 break-words text-slate-900 ${item.multiline ? "whitespace-pre-wrap" : ""}`}>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}

const UNAVAILABLE_TEXT: Record<string, string> = {
  source_deleted: "来源文档或片段已删除，下面是回答时保存的片段。",
  historical_version: "引用的是旧版本，旧版本原文仅文档所有者可查看；下面是回答时保存的片段，可到文档中核对当前版本。",
};

/**
 * U-02: the reader checks the citation against the cited block and the rest of
 * its section. Everything shown is the indexed (redacted) text the reader may
 * already preview; historical versions and deleted sources fall back to the
 * snapshot saved with the answer.
 */
export function CitationDetail({ citation, token }: { citation: Citation; token: string }) {
  const location = citation.page ? `第 ${citation.page} 页` : citation.heading_path || "文档片段";
  const citationId = citation.id ?? "";
  const contextQuery = useQuery({
    queryKey: ["citation-context", citationId],
    queryFn: () => getCitationContext(token, citationId),
    enabled: Boolean(token && citationId),
    retry: false,
    staleTime: 60_000,
  });
  const context = contextQuery.data;
  // A historical chunk only opens for owners; everyone else lands on the
  // document's current version instead of a failing preview.
  const currentVersion = (context?.version_status ?? citation.version_status ?? "current") === "current";
  const href = `/kb/${citation.knowledge_base_id}/documents?document=${encodeURIComponent(citation.document_id)}${citation.chunk_id && currentVersion ? `&chunk=${encodeURIComponent(citation.chunk_id)}` : ""}`;
  const versionText = versionStatusText(context ?? citation);
  const applicability = context?.applicability ?? citation.applicability ?? null;
  const period = applicabilityPeriod(applicability);
  const lapsed = applicabilityLapsed(applicability);
  return (
    <div className="min-w-0 space-y-5 p-4 [overflow-wrap:anywhere]">
      <div className="min-w-0">
        <p className="text-xs text-slate-500 [overflow-wrap:anywhere]">{citation.knowledge_base_name}</p>
        <h3 className="mt-1 text-sm font-semibold text-slate-950 [overflow-wrap:anywhere]">{citation.filename}</h3>
        <p className="mt-1 text-xs text-slate-500 [overflow-wrap:anywhere]">版本 {citation.version_no} · {location}</p>
        {applicability ? (
          <p aria-label="适用状态" className="mt-2 flex flex-wrap items-center gap-2 text-xs">
            <span className={`inline-flex items-center rounded px-2 py-0.5 font-medium ${lapsed ? "bg-amber-50 text-amber-900" : "bg-slate-100 text-slate-700"}`}>{applicabilityLabel(applicability.status)}</span>
            {period ? <span className="text-slate-600">{period}</span> : null}
          </p>
        ) : null}
        {versionText ? <p role="note" className="mt-2 border-l-2 border-amber-500 bg-amber-50 px-3 py-2 text-xs leading-5 text-amber-900">{versionText}</p> : null}
      </div>
      {contextQuery.isLoading ? <div aria-label="正在加载上下文" className="space-y-2"><div className="skeleton h-4 w-full rounded" /><div className="skeleton h-4 w-2/3 rounded" /></div> : null}
      {context?.context_available ? (
        <section aria-label="引用所在章节" className="min-w-0">
          <p className="mb-2 text-xs font-medium text-slate-500 [overflow-wrap:anywhere]">所在章节{context.heading_path ? `：${context.heading_path}` : ""}</p>
          {context.more_before ? <p className="mb-2 text-xs text-slate-400">…… 前文省略</p> : null}
          <ol className="space-y-2">
            {context.blocks.map((block) => (
              <li
                key={block.chunk_id}
                aria-current={block.cited ? "true" : undefined}
                className={block.cited ? "rounded-lg border-l-2 border-brand-600 bg-brand-50 px-3 py-2" : "px-3 text-slate-500"}
              >
                {block.cited ? <p className="mb-1 text-xs font-medium text-brand-700">引用内容{block.block_type === "table" ? "（表格）" : ""}</p> : null}
                <p className={`whitespace-pre-wrap text-sm leading-7 [overflow-wrap:anywhere] ${block.cited ? "text-slate-900" : ""}`}>{block.content}</p>
              </li>
            ))}
          </ol>
          {context.more_after ? <p className="mt-2 text-xs text-slate-400">…… 后文省略，可在文档中查看全文</p> : null}
        </section>
      ) : (
        <div className="min-w-0">
          {context && context.unavailable_reason ? <p className="mb-2 text-xs leading-5 text-slate-600">{UNAVAILABLE_TEXT[context.unavailable_reason]}</p> : null}
          {contextQuery.isError ? <p className="mb-2 text-xs leading-5 text-slate-600">暂时无法加载上下文，下面是回答时保存的片段。</p> : null}
          <p className="mb-2 text-xs font-medium text-slate-500">原文片段</p>
          <p className="whitespace-pre-wrap text-sm leading-7 text-slate-800 [overflow-wrap:anywhere]">{context?.snapshot ?? citation.snippet}</p>
        </div>
      )}
      {(context?.version_status ?? citation.version_status) === "deleted" ? null : <Link href={href} className="inline-flex min-h-9 items-center gap-2 rounded-lg border border-slate-300 px-3 text-sm font-medium text-slate-800 hover:bg-slate-50"><Icon name="external-link" className="h-4 w-4" />{currentVersion ? "定位到文档" : "查看文档当前版本"}</Link>}
    </div>
  );
}

function AgentDetail({ runId, token, onUpdated }: { runId: string; token: string; onUpdated: () => void }) {
  const session = useAppSession();
  const queryClient = useQueryClient();
  const runQuery = useQuery(agentRunOptions(token, session.user?.id ?? "", runId));
  const [actingApproval, setActingApproval] = useState("");
  const [approvalError, setApprovalError] = useState("");
  const run = runQuery.data;
  const decide = async (approvalId: string, decision: "approved" | "rejected") => {
    setActingApproval(approvalId);
    setApprovalError("");
    try {
      await decideAgentApproval(token, runId, approvalId, decision);
      await queryClient.invalidateQueries({ queryKey: agentRunKey(session.user?.id ?? "", runId) });
      onUpdated();
    } catch (err) {
      setApprovalError(err instanceof Error ? agentErrorMessage(err.message) : "审批处理失败，请刷新后重试。");
    } finally {
      setActingApproval("");
    }
  };
  if (runQuery.isLoading) return <div className="space-y-3 p-4"><div className="skeleton h-5 w-2/3 rounded" /><div className="skeleton h-16 w-full rounded" /></div>;
  if (runQuery.isError || !run) return <p className="p-4 text-sm text-red-700">任务详情暂时无法加载。</p>;
  const pending = run.approvals.find((approval) => approval.status === "pending");
  const pendingStep = pending ? run.steps.find((step) => step.id === pending.agent_step_id) ?? null : null;
  const user = session.user;
  const canApprove = Boolean(
    pending
      && user
      && (
        (pending.approver_id === user.id && (pending.self_approval || pending.requester_id !== user.id))
        || (pending.self_approval && pending.requester_id === user.id)
        || (user.role === "admin" && pending.requester_id !== user.id)
      ),
  );
  const demoAwaitingAdmin = Boolean(run.simulated && user?.is_demo && pending && !canApprove);
  const showAdminMetrics = Boolean(user?.role === "admin" && !user?.is_demo);
  const ticketKey = typeof run.result.ticket_key === "string" ? run.result.ticket_key : "";
  const maxStepDuration = Math.max(
    1,
    ...run.steps.map((step) => (typeof step.duration_ms === "number" ? step.duration_ms : 0)),
  );
  return (
    <div className="space-y-5 p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0"><p className="text-xs text-slate-500">{run.simulated ? "模拟任务" : "任务"}</p><p className="mt-1 break-words text-sm font-medium text-slate-900">{run.input}</p></div>
        <StatusBadge variant={agentStatusVariant(run.status)}>{run.simulated && run.status === "completed" ? "模拟已完成" : agentStatusLabel(run.status)}</StatusBadge>
      </div>
      {showAdminMetrics ? (
        <dl className="grid grid-cols-2 gap-2 text-xs" aria-label="管理员任务耗时统计">
          <div className="rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2">
            <dt className="text-slate-500">总耗时</dt>
            <dd className="mt-0.5 font-mono font-semibold tabular-nums text-slate-900">
              {formatDurationMs(run.total_duration_ms)}
            </dd>
          </div>
          <div className="rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2">
            <dt className="text-slate-500">执行步数</dt>
            <dd className="mt-0.5 font-mono font-semibold tabular-nums text-slate-900">
              {run.steps.length} 步
            </dd>
          </div>
        </dl>
      ) : null}
      {run.error ? (
        <div className="border-l-2 border-red-500 bg-red-50 px-3 py-2 text-sm leading-6 text-red-800">
          <p>{agentRunErrorMessage(run.error, run.result)}</p>
          {run.result?.write_outcome === "indeterminate" ? (
            <button
              type="button"
              onClick={() => void runQuery.refetch()}
              className="mt-1 text-xs font-medium text-red-900 underline hover:no-underline"
            >
              刷新对账状态
            </button>
          ) : null}
        </div>
      ) : null}
      <section>
        <h3 className="text-xs font-medium text-slate-500">执行过程</h3>
        <ol className="mt-2 space-y-2">
          {run.steps.map((step) => {
            const hasArgs = step.arguments && Object.keys(step.arguments).length > 0;
            const barWidth =
              showAdminMetrics && typeof step.duration_ms === "number" && step.duration_ms > 0
                ? Math.max(4, Math.round((step.duration_ms / maxStepDuration) * 100))
                : 0;
            return (
              <li key={step.id} className={`border-l pl-3 ${pendingStep?.id === step.id ? "border-amber-500" : "border-slate-200"}`}>
                <div className="flex items-center justify-between gap-2">
                  <span className="min-w-0 text-sm text-slate-800">
                    {step.sequence}. {agentToolLabel(step.tool_name)}
                    {pendingStep?.id === step.id ? <span className="ml-2 text-xs font-medium text-amber-800">当前审批</span> : null}
                  </span>
                  <div className="flex shrink-0 items-center gap-1.5">
                    {showAdminMetrics && typeof step.duration_ms === "number" ? (
                      <span className="font-mono text-[11px] tabular-nums text-slate-500">
                        {formatDurationMs(step.duration_ms)}
                      </span>
                    ) : null}
                    <StatusBadge variant={agentStatusVariant(step.status)}>{agentStatusLabel(step.status)}</StatusBadge>
                  </div>
                </div>
                {barWidth > 0 ? (
                  <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-slate-100" aria-hidden="true">
                    <div className="h-full rounded-full bg-brand-500/80" style={{ width: `${barWidth}%` }} />
                  </div>
                ) : null}
                {showAdminMetrics && hasArgs ? (
                  <details className="mt-1 text-xs text-slate-600">
                    <summary className="cursor-pointer text-[11px] text-slate-500 hover:text-slate-700">参数摘要（已脱敏）</summary>
                    <pre className="mt-1 overflow-x-auto rounded bg-slate-50 p-2 font-mono text-[11px] text-slate-700">{JSON.stringify(step.arguments, null, 2)}</pre>
                  </details>
                ) : null}
                {step.error ? <p className="mt-1 text-xs text-red-700">{agentErrorMessage(step.error)}</p> : null}
              </li>
            );
          })}
        </ol>
      </section>
      {pending ? <section className="border-l-2 border-amber-500 bg-amber-50 px-3 py-3"><h3 className="text-sm font-semibold text-amber-950">{demoAwaitingAdmin ? "模拟操作等待审批" : run.simulated ? "批准模拟操作" : pending.self_approval ? "自审确认" : "批准待执行操作"}</h3><p className="mt-1 text-sm leading-6 text-amber-900">{demoAwaitingAdmin ? "已提交平台管理员审批，请等待处理。" : run.simulated ? "请核对本次操作后再决定是否执行。" : pending.self_approval ? "你是该知识库的唯一所有者，将自行确认本次写操作。" : "请由另一有权者核对本次操作后再决定是否执行。"}</p>{pendingStep ? <PendingStepDetail step={pendingStep} /> : <p role="alert" className="mt-2 text-sm text-red-700">无法定位本次审批对应的执行步骤，请刷新后再核对；在看到待执行内容之前不能批准。</p>}{approvalError ? <p role="alert" className="mt-2 text-sm text-red-700">{approvalError}</p> : null}{canApprove ? <div className="mt-3 flex gap-2"><button type="button" disabled={Boolean(actingApproval) || !pendingStep} onClick={() => void decide(pending.id, "approved")} className="min-h-9 rounded-lg bg-brand-600 px-3 text-sm font-medium text-white hover:bg-brand-700 disabled:opacity-50">批准</button><button type="button" disabled={Boolean(actingApproval)} onClick={() => void decide(pending.id, "rejected")} className="min-h-9 rounded-lg border border-slate-300 bg-white px-3 text-sm font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-50">拒绝</button></div> : demoAwaitingAdmin ? null : <p className="mt-2 text-sm text-amber-900">当前账号不能处理该审批。</p>}</section> : null}
      {ticketKey ? <section><h3 className="text-xs font-medium text-slate-500">结果</h3><p className="mt-2 text-sm text-slate-900">{run.simulated ? "模拟工单号" : "工单号"}：{ticketKey}</p></section> : null}
      {typeof run.result.answer === "string" && run.result.answer.trim() ? <section><h3 className="text-xs font-medium text-slate-500">{run.status === "completed" ? "回答" : "状态说明"}</h3><p className="mt-2 whitespace-pre-wrap break-words text-sm leading-7 text-slate-900">{run.result.answer}</p></section> : null}
    </div>
  );
}

function TraceDetail({ message, token }: { message: Message; token: string }) {
  const traceQuery = useQuery({
    queryKey: ["message-trace", message.id],
    queryFn: ({ signal }) => getMessageTrace(token, message.id, signal),
    enabled: Boolean(token && message.id),
    retry: false,
    staleTime: 60_000,
  });

  if (traceQuery.isLoading) {
    return (
      <div className="space-y-3 p-4" aria-label="正在加载执行链路">
        <div className="skeleton h-14 w-full rounded-lg" />
        <div className="skeleton h-28 w-full rounded-lg" />
      </div>
    );
  }
  if (traceQuery.isError) {
    const missing = traceQuery.error instanceof ApiError && traceQuery.error.status === 404;
    return (
      <div className="space-y-2 p-4 text-sm text-slate-600">
        <p>{missing ? "此回答没有可查看的执行记录（可能早于该功能上线或已过期）。" : "执行链路加载失败，请稍后重试。"}</p>
      </div>
    );
  }
  const trace = traceQuery.data?.trace;
  if (!trace) {
    return <p className="p-4 text-sm text-slate-600">此回答暂无结构化执行记录。</p>;
  }
  return (
    <div className="p-4">
      <TraceWaterfall
        trace={trace}
        fallbackLatencyMs={message.latency_ms}
        tokenIn={message.token_in}
        tokenOut={message.token_out}
        costUsd={message.cost}
      />
    </div>
  );
}

export function WorkbenchInspector({
  citation,
  citations = [],
  onSelectCitation,
  runId,
  traceMessage = null,
  showAdminTrace = false,
  open = true,
  activeTab,
  onTabChange,
  onClose,
  token,
  onRunUpdated,
}: {
  citation: Citation | null;
  citations?: Citation[];
  onSelectCitation?: (citation: Citation) => void;
  runId: string | null;
  traceMessage?: Message | null;
  showAdminTrace?: boolean;
  open?: boolean;
  activeTab: InspectorTab;
  onTabChange: (tab: InspectorTab) => void;
  onClose: () => void;
  token: string;
  onRunUpdated: () => void;
}) {
  const [desktop, setDesktop] = useState(false);
  const canShowTrace = Boolean(showAdminTrace && traceMessage);
  const hasContent = Boolean(citation || runId || canShowTrace);

  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const query = window.matchMedia("(min-width: 1024px)");
    const sync = () => setDesktop(query.matches);
    sync();
    if (typeof query.addEventListener === "function") {
      query.addEventListener("change", sync);
      return () => query.removeEventListener("change", sync);
    }
    query.addListener(sync);
    return () => query.removeListener(sync);
  }, []);

  const activeCitationIndex = citation
    ? citations.findIndex((item) => (
      (item.id && citation.id && item.id === citation.id)
      || (item.chunk_id === citation.chunk_id && item.document_id === citation.document_id)
    ))
    : -1;
  const showCitationSwitcher = activeTab === "citation" && citations.length > 1 && Boolean(onSelectCitation);
  const canStepCitation = showCitationSwitcher && activeCitationIndex >= 0 && Boolean(onSelectCitation);

  useEffect(() => {
    if (!open || !canStepCitation || !onSelectCitation) return;
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (target && (target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName))) {
        return;
      }
      if (event.key === "ArrowLeft" && activeCitationIndex > 0) {
        event.preventDefault();
        onSelectCitation(citations[activeCitationIndex - 1]);
      } else if (event.key === "ArrowRight" && activeCitationIndex < citations.length - 1) {
        event.preventDefault();
        onSelectCitation(citations[activeCitationIndex + 1]);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [activeCitationIndex, canStepCitation, citations, onSelectCitation, open]);

  if (!hasContent || !open) return null;
  const renderContent = (inDrawer: boolean) => {
    const tabCount = [Boolean(citation), Boolean(runId), canShowTrace].filter(Boolean).length;
    // Drawer already renders a top title bar with a close button, so only show tabs when multiple exist.
    const showTopBar = !inDrawer || tabCount > 1;
    return (
      <>
        {showTopBar ? (
          <div className="flex min-h-12 items-center gap-1 border-b border-slate-200 px-3">
            {citation ? <button type="button" onClick={() => onTabChange("citation")} className={`min-h-10 border-b-2 px-2 text-sm font-medium ${activeTab === "citation" ? "border-brand-600 text-brand-700" : "border-transparent text-slate-600"}`}>来源{citations.length > 1 ? `（${citations.length}）` : ""}</button> : null}
            {runId ? <button type="button" onClick={() => onTabChange("agent")} className={`min-h-10 border-b-2 px-2 text-sm font-medium ${activeTab === "agent" ? "border-brand-600 text-brand-700" : "border-transparent text-slate-600"}`}>任务</button> : null}
            {canShowTrace ? <button type="button" onClick={() => onTabChange("trace")} className={`min-h-10 border-b-2 px-2 text-sm font-medium ${activeTab === "trace" ? "border-brand-600 text-brand-700" : "border-transparent text-slate-600"}`}>执行链路</button> : null}
            {!inDrawer ? <IconButton label="关闭详情" icon="close" onClick={onClose} className="ml-auto" /> : null}
          </div>
        ) : null}
        {showCitationSwitcher && onSelectCitation ? (
          <nav aria-label="来源切换" className="space-y-2 border-b border-slate-100 bg-slate-50/70 px-4 py-2.5">
            {activeCitationIndex >= 0 ? (
              <div className="flex items-center justify-between gap-2 text-xs text-slate-500">
                <span className="tabular-nums">第 {activeCitationIndex + 1} / {citations.length} 处引用</span>
                <div className="inline-flex items-center gap-1">
                  <button
                    type="button"
                    aria-label="上一处引用"
                    disabled={activeCitationIndex <= 0}
                    onClick={() => onSelectCitation(citations[activeCitationIndex - 1])}
                    className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-slate-200 bg-white text-slate-600 transition-colors hover:border-slate-300 hover:text-slate-950 disabled:pointer-events-none disabled:opacity-40"
                  >
                    <Icon name="chevron-left" size="xs" />
                  </button>
                  <button
                    type="button"
                    aria-label="下一处引用"
                    disabled={activeCitationIndex >= citations.length - 1}
                    onClick={() => onSelectCitation(citations[activeCitationIndex + 1])}
                    className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-slate-200 bg-white text-slate-600 transition-colors hover:border-slate-300 hover:text-slate-950 disabled:pointer-events-none disabled:opacity-40"
                  >
                    <Icon name="chevron-right" size="xs" />
                  </button>
                </div>
              </div>
            ) : null}
            <div className="flex flex-wrap items-center gap-1.5">
              {citations.map((item, idx) => {
                const selected = idx === activeCitationIndex;
                return (
                  <button
                    key={`${item.id ?? item.chunk_id}-${idx}`}
                    type="button"
                    aria-current={selected ? "true" : undefined}
                    onClick={() => onSelectCitation(item)}
                    title={item.filename}
                    className={`inline-flex max-w-[10.5rem] items-center gap-1 rounded-md border px-2 py-1 text-xs font-medium transition-colors ${
                      selected
                        ? "border-brand-300 bg-brand-50 text-brand-700"
                        : "border-slate-200 bg-white text-slate-600 hover:border-slate-300 hover:text-slate-950"
                    }`}
                  >
                    <span className="shrink-0 font-mono">[{idx + 1}]</span>
                    <span className="truncate">{item.filename}</span>
                  </button>
                );
              })}
            </div>
          </nav>
        ) : null}
        {activeTab === "citation" && citation ? <CitationDetail citation={citation} token={token} /> : null}
        {activeTab === "agent" && runId ? <AgentDetail runId={runId} token={token} onUpdated={onRunUpdated} /> : null}
        {activeTab === "trace" && canShowTrace && traceMessage ? <TraceDetail message={traceMessage} token={token} /> : null}
      </>
    );
  };
  const drawerTitle = activeTab === "citation"
    ? (citations.length > 1 ? `来源详情（${citations.length}）` : "来源详情")
    : activeTab === "trace"
      ? "执行链路"
      : "任务详情";
  return <>
    <aside aria-label="详情" className="hidden w-[320px] shrink-0 overflow-y-auto border-l border-slate-200 bg-white lg:block xl:w-[380px]">{renderContent(false)}</aside>
    {!desktop ? <Drawer open={open} title={drawerTitle} onClose={onClose} className="max-w-none">{renderContent(true)}</Drawer> : null}
  </>;
}
