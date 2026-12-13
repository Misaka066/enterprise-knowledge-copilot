"use client";

import { Icon } from "@/components/ui/icon";
import { StatusBadge } from "@/components/ui/status-badge";
import { formatDurationMs } from "@/components/trace-waterfall";
import { agentStatusLabel, agentStatusVariant, agentToolLabel } from "@/lib/agent-status";
import type { AgentRun, Message } from "@/lib/api/types";

function pendingReceiptSummary(run: AgentRun | null | undefined): string | null {
  if (!run || run.status !== "awaiting_approval") return null;
  const pending = run.approvals?.find((approval) => approval.status === "pending");
  const pendingStep = pending
    ? run.steps.find((step) => step.id === pending.agent_step_id)
    : run.steps.find((step) => step.status === "awaiting_approval");
  if (!pendingStep) return null;
  const action = agentToolLabel(pendingStep.tool_name);
  const args = pendingStep.arguments ?? {};
  const detail =
    typeof args.summary === "string" && args.summary.trim()
      ? args.summary.trim()
      : typeof args.ticket_key === "string" && args.ticket_key.trim()
        ? args.ticket_key.trim()
        : "";
  const verb = pending?.self_approval ? "待你确认执行" : "申请内容";
  return detail ? `${verb}：${action} · ${detail}` : `${verb}：${action}`;
}

export function TaskMessage({
  message,
  run,
  refreshFailed,
  showAdminMetrics = false,
  onOpen,
}: {
  message: Message;
  run?: AgentRun | null;
  refreshFailed?: boolean;
  showAdminMetrics?: boolean;
  onOpen: () => void;
}) {
  const status = run?.status;
  const simulated = Boolean(run?.simulated || run?.execution_mode === "simulated");
  const latestStep = run?.steps[run.steps.length - 1];
  const pendingSummary = pendingReceiptSummary(run);
  const prefix = simulated ? "模拟任务" : "任务";
  const summaries: Record<string, string> = {
    planning: `${prefix}正在规划。`, running: `${prefix}正在处理。`,
    awaiting_approval: `${prefix}已提交审批。`, denied: `${prefix}已被拒绝。`,
    cancelled: `${prefix}已停止。`, failed: `${prefix}未完成。`,
  };
  const serverAnswer = typeof run?.result?.answer === "string" ? run.result.answer.trim() : "";
  const content = serverAnswer
    ? serverAnswer
    : run?.status === "completed"
      ? `${prefix}已完成${run.result.ticket_key ? `，结果为 ${run.result.ticket_key}` : ""}。`
      : status
        ? summaries[status] ?? message.content
        : message.content;
  return (
    <article className="w-full max-w-[820px] py-1">
      <button type="button" onClick={onOpen} className="w-full rounded-lg border border-slate-200 bg-slate-50/70 px-4 py-3 text-left transition-colors hover:border-slate-300 hover:bg-slate-100/80">
        <div className="flex items-start justify-between gap-3">
          <span className="flex min-w-0 items-start gap-2 text-sm font-medium leading-5 text-slate-900"><Icon name="task" size="sm" className="mt-0.5 text-brand-700" /><span className="min-w-0 whitespace-pre-wrap break-words">{content}</span></span>
          <StatusBadge variant={agentStatusVariant(status ?? "planning")}>{simulated && status === "completed" ? "模拟已完成" : status ? agentStatusLabel(status) : "正在读取状态"}</StatusBadge>
        </div>
        {pendingSummary ? (
          <p className="mt-2 truncate text-xs text-slate-700">{pendingSummary}</p>
        ) : latestStep ? (
          <p className="mt-2 break-words text-xs text-slate-600">最近一步：{agentToolLabel(latestStep.tool_name)}</p>
        ) : null}
        {refreshFailed ? <p role="status" className="mt-2 text-xs text-amber-900">状态暂时无法刷新，以上为上次读取结果，正在重试。</p> : null}
        <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500">
          {simulated ? <span>模拟执行</span> : null}
          {showAdminMetrics && run ? (
            <span className="inline-flex items-center gap-1.5 font-mono tabular-nums text-slate-500" aria-label="管理员执行统计">
              <Icon name="activity" size="xs" />
              <span>{run.steps.length} 步</span>
              {run.total_duration_ms != null && run.total_duration_ms > 0 ? (
                <span>· {formatDurationMs(run.total_duration_ms)}</span>
              ) : null}
            </span>
          ) : null}
        </div>
      </button>
    </article>
  );
}
