"use client";

import { useCallback, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Drawer } from "@/components/ui/drawer";
import { Icon } from "@/components/ui/icon";
import { StatusBadge } from "@/components/ui/status-badge";
import { agentErrorMessage, agentStatusLabel, agentStatusVariant } from "@/lib/agent-status";
import { decideAgentApproval, listAgentRuns } from "@/lib/api/domains/agent-runs";
import type { AgentRunSummary } from "@/lib/api/types";

/**
 * finding-01 待审批队列入口：复核者（admin / KB owner）查看指派给自己的待审批任务。
 * 点击任务打开 run inspector 完成审批。
 */
export function PendingApprovalPanel({
  token,
  onOpenRun,
}: {
  token: string;
  onOpenRun: (runId: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const queryClient = useQueryClient();
  const [actingApproval, setActingApproval] = useState("");
  const [actionError, setActionError] = useState("");
  const [actionNotice, setActionNotice] = useState("");
  const pendingQuery = useQuery({
    queryKey: ["pending-approvals", token],
    queryFn: () => listAgentRuns(token, { pendingApprovalFor: true, limit: 50 }),
    enabled: Boolean(token),
    refetchInterval: open ? 15000 : 60000,
    retry: false,
  });

  const openRun = useCallback(
    (runId: string) => {
      setOpen(false);
      onOpenRun(runId);
    },
    [onOpenRun],
  );

  const runs = pendingQuery.data ?? [];

  const decideDemoApproval = useCallback(async (
    run: AgentRunSummary,
    decision: "approved" | "rejected",
  ) => {
    if (!run.pending_approval_id) return;
    setActingApproval(run.pending_approval_id);
    setActionError("");
    setActionNotice("");
    try {
      await decideAgentApproval(token, run.id, run.pending_approval_id, decision);
      await queryClient.invalidateQueries({ queryKey: ["agent-run"] });
      setActionNotice(decision === "approved" ? "模拟任务已批准。" : "模拟任务已拒绝。");
      await pendingQuery.refetch();
    } catch (err) {
      setActionError(
        err instanceof Error
          ? agentErrorMessage(err.message)
          : "审批处理失败，请稍后重试。",
      );
    } finally {
      setActingApproval("");
    }
  }, [pendingQuery, queryClient, token]);

  if (runs.length === 0 && !open) {
    return null;
  }

  return (
    <>
      <button
        type="button"
        aria-label="待审批任务"
        title="待审批任务"
        onClick={() => setOpen((current) => !current)}
        className={`inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg border px-2.5 text-xs font-medium transition-colors ${
          runs.length > 0
            ? "border-amber-200 bg-amber-50 text-amber-900 hover:bg-amber-100/70"
            : "border-slate-200 bg-white text-slate-700 hover:border-slate-300 hover:bg-slate-50 hover:text-slate-950"
        }`}
      >
        <Icon name="check" className="h-3.5 w-3.5" />
        <span aria-hidden="true" className="hidden sm:inline">待审批</span>
        {runs.length > 0 ? (
          <span aria-hidden="true" className="rounded bg-amber-200/80 px-1.5 py-0.5 text-xs font-semibold tabular-nums text-amber-950">
            {runs.length}
          </span>
        ) : null}
      </button>
      <Drawer open={open} title="待审批任务" onClose={() => setOpen(false)} className="max-w-md">
        <div className="space-y-3 p-4">
          <p className="text-xs leading-5 text-slate-500">
            指派给你复核的写操作任务。Demo 模拟任务仅显示审批所需信息。
          </p>
          {actionNotice ? <p role="status" className="text-sm text-emerald-700">{actionNotice}</p> : null}
          {actionError ? <p role="alert" className="text-sm text-red-700">{actionError}</p> : null}
          {pendingQuery.isLoading ? (
            <div className="space-y-2">
              <div className="skeleton h-16 w-full rounded" />
              <div className="skeleton h-16 w-full rounded" />
            </div>
          ) : null}
          {pendingQuery.isError ? (
            <div className="space-y-2">
              <p className="text-sm text-red-700">待审批任务暂时无法加载。</p>
              <Button variant="secondary" size="sm" onClick={() => void pendingQuery.refetch()}>重试</Button>
            </div>
          ) : null}
          {!pendingQuery.isLoading && !pendingQuery.isError && runs.length === 0 ? (
            <p className="text-sm text-slate-600">当前没有需要你审批的任务。</p>
          ) : null}
          {runs.map((run) => run.simulated ? (
            <section key={run.id} className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-3">
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-medium text-amber-950">Demo 模拟写操作</span>
                <StatusBadge variant={agentStatusVariant(run.status)}>{agentStatusLabel(run.status)}</StatusBadge>
              </div>
              <p className="mt-1 text-xs leading-5 text-amber-900">
                工具：{run.pending_approval_tool || "写操作"}
                {run.pending_approval_expires_at
                  ? `，有效期至 ${new Date(run.pending_approval_expires_at).toLocaleString("zh-CN")}`
                  : ""}
              </p>
              <div className="mt-3 flex gap-2">
                <Button
                  size="sm"
                  loading={actingApproval === run.pending_approval_id}
                  disabled={!run.pending_approval_id}
                  onClick={() => void decideDemoApproval(run, "approved")}
                >批准</Button>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={Boolean(actingApproval) || !run.pending_approval_id}
                  onClick={() => void decideDemoApproval(run, "rejected")}
                >拒绝</Button>
              </div>
            </section>
          ) : (
            <button
              key={run.id}
              type="button"
              onClick={() => openRun(run.id)}
              className="w-full rounded-lg border border-slate-200 px-3 py-2 text-left transition-colors hover:border-slate-300 hover:bg-slate-50"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="truncate text-sm font-medium text-slate-900">{run.input}</span>
                <StatusBadge variant={agentStatusVariant(run.status)}>{agentStatusLabel(run.status)}</StatusBadge>
              </div>
              <p className="mt-1 text-xs text-slate-500">等待你审批</p>
            </button>
          ))}
        </div>
      </Drawer>
    </>
  );
}
