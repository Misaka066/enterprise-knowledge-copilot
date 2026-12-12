"use client";

import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useAppSession } from "@/components/app-session-provider";
import { Alert } from "@/components/ui/alert";
import { Button, ButtonLink } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Drawer } from "@/components/ui/drawer";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icon";
import { PageHeader } from "@/components/ui/page-header";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status-badge";
import { TraceWaterfall, formatDurationMs } from "@/components/trace-waterfall";
import { agentStatusLabel, agentStatusVariant, agentToolLabel } from "@/lib/agent-status";
import {
  getObservabilitySummary,
  getObservabilityTraceDetail,
  listObservabilityTraces,
  type ObservabilityTraceItem,
  type TrafficScope,
} from "@/lib/api/domains/observability";

const WINDOW_OPTIONS = [
  { label: "近 1 小时", hours: 1 },
  { label: "近 24 小时", hours: 24 },
  { label: "近 7 天", hours: 168 },
  { label: "近 30 天", hours: 720 },
];

const SLOW_OPTIONS: Array<{ label: string; value: number | null }> = [
  { label: "全部耗时", value: null },
  { label: "> 3 秒", value: 3000 },
  { label: "> 10 秒", value: 10000 },
];

const TRACE_PAGE_SIZE = 20;
const HEADER_SELECT_CLASS = "h-8 rounded-lg border border-slate-200 bg-white px-2.5 py-0 text-xs font-medium leading-8 text-slate-800";

function traceStatusLabel(status: string): string {
  switch (status) {
    case "completed":
      return "正常";
    case "degraded":
      return "降级";
    case "failed":
      return "失败";
    case "processing": return "处理中";
    case "awaiting_approval": return "待审批";
    case "cancelled": return "已取消";
    case "denied": return "已拒绝";
    default:
      return status;
  }
}

function traceStatusVariant(status: string): "success" | "warning" | "error" | "info" | "neutral" {
  switch (status) {
    case "completed":
      return "success";
    case "degraded":
    case "awaiting_approval":
      return "warning";
    case "failed":
    case "denied":
      return "error";
    case "processing":
      return "info";
    default:
      return "neutral";
  }
}

function circuitStateLabel(state: string): string {
  switch (state) {
    case "closed":
      return "健康";
    case "open":
      return "熔断中";
    case "half_open_pending":
      return "半开探测";
    default:
      return state;
  }
}

function circuitStateVariant(state: string): "success" | "warning" | "error" | "neutral" {
  switch (state) {
    case "closed":
      return "success";
    case "open":
      return "error";
    case "half_open_pending":
      return "warning";
    default:
      return "neutral";
  }
}

function formatDateTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export default function AdminObservabilityPage() {
  const session = useAppSession();
  const token = session.token;
  const isAdmin = Boolean(session.user?.role === "admin" && !session.user?.is_demo);

  const [hours, setHours] = useState(24);
  const [workspaceId, setWorkspaceId] = useState("");
  const [trafficScope, setTrafficScope] = useState<TrafficScope>("all");
  const [kind, setKind] = useState<"all" | "chat" | "agent">("all");
  const [minLatencyMs, setMinLatencyMs] = useState<number | null>(null);
  const [statusFilter, setStatusFilter] = useState("all");
  const [failoverOnly, setFailoverOnly] = useState(false);
  const [searchInput, setSearchInput] = useState("");
  const [offset, setOffset] = useState(0);
  const [selectedTrace, setSelectedTrace] = useState<ObservabilityTraceItem | null>(null);

  const enabled = session.status === "authenticated" && Boolean(token) && isAdmin;

  const summaryQuery = useQuery({
    queryKey: ["admin-observability-summary", hours, workspaceId, trafficScope],
    queryFn: ({ signal }) =>
      getObservabilitySummary(token, { hours, workspaceId: workspaceId || undefined, trafficScope }, signal),
    enabled,
    retry: false,
  });

  const tracesQuery = useQuery({
    queryKey: [
      "admin-observability-traces",
      hours,
      workspaceId,
      trafficScope,
      kind,
      minLatencyMs,
      statusFilter,
      failoverOnly,
      searchInput.trim(),
      offset,
    ],
    queryFn: ({ signal }) =>
      listObservabilityTraces(
        token,
        {
          hours,
          workspaceId: workspaceId || undefined,
          trafficScope,
          kind,
          minLatencyMs,
          status: statusFilter,
          failoverOnly,
          q: searchInput.trim() || undefined,
          limit: TRACE_PAGE_SIZE,
          offset,
        },
        signal,
      ),
    enabled,
    retry: false,
  });

  const detailQuery = useQuery({
    queryKey: ["admin-observability-detail", selectedTrace?.kind, selectedTrace?.id],
    queryFn: ({ signal }) =>
      getObservabilityTraceDetail(token, selectedTrace!.kind, selectedTrace!.id, signal),
    enabled: enabled && Boolean(selectedTrace),
    retry: false,
  });

  const summary = summaryQuery.data;
  const traces = tracesQuery.data;
  const maxStageMs = useMemo(
    () => Math.max(1, ...(summary?.stage_breakdown.map((s) => s.p95_ms || s.avg_ms) ?? [1])),
    [summary],
  );
  const maxToolMs = useMemo(
    () => Math.max(1, ...(summary?.tool_breakdown.map((t) => t.p95_ms ?? t.avg_ms ?? 0) ?? [1])),
    [summary],
  );
  const maxModelMs = useMemo(
    () => Math.max(1, ...(summary?.model_breakdown.map((m) => m.p95_ms || m.avg_ms) ?? [1])),
    [summary],
  );

  function resetTraceFilters() {
    setKind("all");
    setMinLatencyMs(null);
    setStatusFilter("all");
    setFailoverOnly(false);
    setSearchInput("");
    setOffset(0);
  }

  function refreshAll() {
    void summaryQuery.refetch();
    void tracesQuery.refetch();
  }

  if (session.status === "loading") {
    return (
      <main className="mx-auto max-w-6xl space-y-5 px-4 py-6 sm:px-6">
        <Skeleton className="h-10 w-64" />
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
        </div>
      </main>
    );
  }

  if (!isAdmin) {
    return (
      <main className="mx-auto max-w-4xl space-y-4 px-4 py-8 sm:px-6">
        <Alert variant="warning" title="需要平台管理员权限">
          运维观测台包含会话耗时、阶段调用链、工具执行与路由熔断数据，仅平台管理员可查看。
        </Alert>
        <ButtonLink href="/" variant="secondary">返回工作台</ButtonLink>
      </main>
    );
  }

  const overview = summary?.overview;
  const demoRequests = overview?.demo_requests ?? 0;
  const issuePercent = overview?.issue_rate != null ? `${(overview.issue_rate * 100).toFixed(1)}%` : "—";
  const openCircuits = summary?.provider_routes.filter((r) => r.circuit.state !== "closed").length ?? 0;

  return (
    <main className="mx-auto max-w-6xl space-y-5 px-4 py-6 sm:px-6">
      <PageHeader
        className="sm:max-lg:flex-col"
        title="运维观测"
        description="全链路排查问答与 Agent 会话耗时、阶段瓶颈、工具调用健康度、模型延迟与备选切换。"
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5" role="group" aria-label="时间窗口">
              {WINDOW_OPTIONS.map((option) => (
                <button
                  key={option.hours}
                  type="button"
                  onClick={() => {
                    setHours(option.hours);
                    setOffset(0);
                  }}
                  aria-pressed={hours === option.hours}
                  className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${
                    hours === option.hours
                      ? "bg-white text-slate-950 shadow-xs"
                      : "text-slate-600 hover:text-slate-950"
                  }`}
                >
                  {option.label}
                </button>
              ))}
            </div>
            <select
              aria-label="筛选工作区"
              value={workspaceId}
              onChange={(event) => {
                setWorkspaceId(event.target.value);
                setOffset(0);
              }}
              className={HEADER_SELECT_CLASS}
            >
              <option value="">全部工作区</option>
              {session.workspaces.map((ws) => (
                <option key={ws.id} value={ws.id}>{ws.name}</option>
              ))}
            </select>
            <select
              aria-label="流量范围"
              value={trafficScope}
              onChange={(event) => {
                setTrafficScope(event.target.value as TrafficScope);
                setOffset(0);
              }}
              className={HEADER_SELECT_CLASS}
            >
              <option value="all">全部流量</option>
              <option value="standard">仅正式账号</option>
              <option value="demo">仅临时演示</option>
            </select>
            <Button
              type="button"
              size="sm"
              variant="secondary"
              loading={summaryQuery.isFetching || tracesQuery.isFetching}
              onClick={refreshAll}
            >
              刷新
            </Button>
          </div>
        }
      />

      {summaryQuery.isError ? (
        <Alert variant="error" title="汇总指标加载失败">
          {summaryQuery.error instanceof Error ? summaryQuery.error.message : "请稍后重试。"}
        </Alert>
      ) : null}

      {openCircuits > 0 ? (
        <Alert variant="warning" title={`检测到 ${openCircuits} 条供应商路由处于熔断或半开状态`}>
          请求已按策略自动切换至备选模型路由，请在下方“供应商路由健康”卡片查看恢复倒计时。
        </Alert>
      ) : null}

      {/* KPI Row */}
      <section aria-label="核心运行指标" className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <button
          type="button"
          onClick={resetTraceFilters}
          className="rounded-xl border border-slate-200 bg-white p-4 text-left transition-colors hover:border-brand-300 hover:bg-slate-50/50"
        >
          <p className="text-xs font-medium text-slate-500">总请求数</p>
          <p className="mt-1 font-mono text-2xl font-semibold tabular-nums text-slate-950">
            {overview ? overview.total_requests : "—"}
          </p>
          <p className="mt-1 text-xs text-slate-500">
            问答 {overview?.chat_turns ?? 0} · Agent {overview?.agent_runs ?? 0}
            {demoRequests > 0 ? <span className="whitespace-nowrap"> · 含临时演示 {demoRequests}</span> : null}
          </p>
        </button>

        <button
          type="button"
          onClick={() => {
            setMinLatencyMs(3000);
            setOffset(0);
          }}
          className="rounded-xl border border-slate-200 bg-white p-4 text-left transition-colors hover:border-brand-300 hover:bg-slate-50/50"
        >
          <p className="text-xs font-medium text-slate-500">P50 / P95 总耗时</p>
          <p className="mt-1 font-mono text-2xl font-semibold tabular-nums text-slate-950">
            {formatDurationMs(overview?.p50_latency_ms)} / {formatDurationMs(overview?.p95_latency_ms)}
          </p>
          <p className="mt-1 text-xs text-slate-500">
            平均 TTFT {formatDurationMs(overview?.avg_ttft_ms)} · 点击筛选慢请求
          </p>
        </button>

        <button
          type="button"
          onClick={() => {
            resetTraceFilters();
            setStatusFilter("issues");
          }}
          className="rounded-xl border border-slate-200 bg-white p-4 text-left transition-colors hover:border-brand-300 hover:bg-slate-50/50"
        >
          <p className="text-xs font-medium text-slate-500">异常 / 降级率</p>
          <p className={`mt-1 font-mono text-2xl font-semibold tabular-nums ${
            overview?.issue_rate != null && overview.issue_rate >= 0.1
              ? "text-red-700"
              : overview?.issue_rate != null && overview.issue_rate > 0
                ? "text-amber-700"
                : "text-emerald-700"
          }`}>
            {issuePercent}
          </p>
          <p className="mt-1 text-xs text-slate-500">
            失败 {overview?.failed_count ?? 0} · 降级 {overview?.degraded_count ?? 0}
            {overview?.issue_denominator != null && ` · 计入 ${overview.issue_denominator} 条`}
          </p>
        </button>

        <button
          type="button"
          onClick={() => {
            resetTraceFilters();
            setFailoverOnly(!failoverOnly);
          }}
          className="rounded-xl border border-slate-200 bg-white p-4 text-left transition-colors hover:border-brand-300 hover:bg-slate-50/50"
        >
          <p className="text-xs font-medium text-slate-500">备选切换 / 累计费用</p>
          <p className="mt-1 font-mono text-2xl font-semibold tabular-nums text-slate-950">
            {overview?.failover_count ?? 0} 次
          </p>
          <p className="mt-1 text-xs text-slate-500">
            涉及 {overview?.failover_turns ?? 0} 轮 · 费用 ${(overview?.total_cost_usd ?? 0).toFixed(4)}
          </p>
        </button>
      </section>

      {overview?.status_counts && (
        <div className="space-y-1 text-xs text-slate-600">
          <p>问答 ${overview.chat_cost_usd?.toFixed(4)} · 任务 ${overview.agent_cost_usd?.toFixed(4)} · 预留 ${overview.reserved_cost_usd?.toFixed(4)}（未计入总额） · 费用未知 {overview.unknown_agent_cost_count} 条</p>
          <p>处理中 {overview.status_counts.processing ?? 0} · 待审批 {overview.status_counts.awaiting_approval ?? 0} · 已拒绝 {overview.status_counts.denied ?? 0} · 已取消 {overview.status_counts.cancelled ?? 0} · 缺少问答链路 {overview.missing_trace_count} 条 · 切换未记录 {overview.missing_failover_count} 条</p>
        </div>
      )}
      {/* 2x2 Breakdown Grid */}
      <section className="grid gap-4 lg:grid-cols-2" aria-label="阶段与工具观测分析">
        <Card className="p-4">
          <div className="mb-3 flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-slate-950">问答各阶段耗时分布</h2>
            <span className="text-xs text-slate-500">平均 / P95</span>
          </div>
          {summaryQuery.isLoading ? (
            <div className="space-y-2"><Skeleton className="h-6 w-full" /><Skeleton className="h-6 w-5/6" /></div>
          ) : !summary?.stage_breakdown.length ? (
            <p className="py-6 text-center text-xs text-slate-500">当前时间窗口内暂无阶段耗时记录。</p>
          ) : (
            <div className="space-y-2.5">
              {summary.stage_breakdown.map((stage) => {
                const avgPct = Math.max(3, Math.round((stage.avg_ms / maxStageMs) * 100));
                const p95Pct = Math.max(avgPct, Math.round((stage.p95_ms / maxStageMs) * 100));
                return (
                  <div key={stage.name} className="space-y-1 text-xs">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-medium text-slate-800">
                        {stage.label} <span className="text-slate-400">({stage.count})</span>
                      </span>
                      <span className="font-mono tabular-nums text-slate-600">
                        {formatDurationMs(stage.avg_ms)} / {formatDurationMs(stage.p95_ms)}
                      </span>
                    </div>
                    <div className="relative h-2 w-full overflow-hidden rounded-full bg-slate-100">
                      <div className="absolute inset-y-0 left-0 rounded-full bg-brand-200" style={{ width: `${p95Pct}%` }} />
                      <div className="absolute inset-y-0 left-0 rounded-full bg-brand-600" style={{ width: `${avgPct}%` }} />
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </Card>

        <Card className="p-4">
          <div className="mb-3 flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-slate-950">Agent 工具调用耗时与成功率</h2>
            <span className="text-xs text-slate-500">调用次 · 成功率 · 平均耗时</span>
          </div>
          {summaryQuery.isLoading ? (
            <div className="space-y-2"><Skeleton className="h-6 w-full" /><Skeleton className="h-6 w-4/5" /></div>
          ) : !summary?.tool_breakdown.length ? (
            <p className="py-6 text-center text-xs text-slate-500">当前时间窗口内暂无 Agent 工具调用。</p>
          ) : (
            <div className="space-y-2.5">
              {summary.tool_breakdown.map((tool) => {
                const widthPct = tool.avg_ms != null ? Math.max(4, Math.round((tool.avg_ms / maxToolMs) * 100)) : 4;
                const rate = tool.success_rate != null ? Math.round(tool.success_rate * 100) : null;
                return (
                  <div key={tool.tool_name} className="space-y-1 text-xs">
                    <div className="flex items-center justify-between gap-2">
                      <span className="min-w-0 truncate font-medium text-slate-800">
                        {agentToolLabel(tool.tool_name)}
                        <span className="ml-1.5 font-mono text-[11px] text-slate-400">({tool.calls})</span>
                      </span>
                      <div className="flex shrink-0 items-center gap-2">
                        {rate != null ? (
                          <StatusBadge variant={rate >= 95 ? "success" : rate >= 80 ? "warning" : "error"}>
                            {rate}%
                          </StatusBadge>
                        ) : null}
                        <span className="font-mono tabular-nums text-slate-600">
                          {formatDurationMs(tool.avg_ms)}
                        </span>
                      </div>
                    </div>
                    <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-100">
                      <div className="h-full rounded-full bg-teal-600" style={{ width: `${widthPct}%` }} />
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </Card>

        <Card className="p-4">
          <div className="mb-3 flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-slate-950">供应商路由健康与熔断状态</h2>
            <span className="text-xs text-slate-500">实时熔断器快照</span>
          </div>
          {summaryQuery.isLoading ? (
            <div className="space-y-2"><Skeleton className="h-6 w-full" /><Skeleton className="h-6 w-4/5" /></div>
          ) : !summary?.provider_routes.length ? (
            <p className="py-6 text-center text-xs text-slate-500">尚未记录活跃路由快照（发起请求后自动更新）。</p>
          ) : (
            <div className="divide-y divide-slate-100 text-xs">
              {summary.provider_routes.map((route) => (
                <div key={route.route_hash} className="flex items-center justify-between gap-2 py-2">
                  <div className="min-w-0">
                    <p className="truncate font-mono font-medium text-slate-900">
                      {route.provider} / {route.model}
                    </p>
                    <p className="text-[11px] text-slate-500">
                      {route.capability} · {route.purpose}
                      {route.circuit.recent_retryable_failures > 0
                        ? ` · 近期重试失败 ${route.circuit.recent_retryable_failures} 次`
                        : ""}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    {route.circuit.retry_after_seconds > 0 ? (
                      <span className="font-mono text-[11px] text-amber-700">
                        {Math.ceil(route.circuit.retry_after_seconds)}s 后恢复
                      </span>
                    ) : null}
                    <StatusBadge variant={circuitStateVariant(route.circuit.state)}>
                      {circuitStateLabel(route.circuit.state)}
                    </StatusBadge>
                  </div>
                </div>
              ))}
            </div>
          )}
        </Card>

        <Card className="p-4">
          <div className="mb-3 flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-slate-950">模型调用量与延迟对比</h2>
            <span className="text-xs text-slate-500">调用 · 均耗时 · 费用</span>
          </div>
          {summaryQuery.isLoading ? (
            <div className="space-y-2"><Skeleton className="h-6 w-full" /><Skeleton className="h-6 w-4/5" /></div>
          ) : !summary?.model_breakdown.length ? (
            <p className="py-6 text-center text-xs text-slate-500">当前时间窗口内暂无模型调用记录。</p>
          ) : (
            <div className="space-y-2.5">
              {summary.model_breakdown.map((m) => {
                const widthPct = Math.max(4, Math.round((m.avg_ms / maxModelMs) * 100));
                return (
                  <div key={`${m.provider}:${m.model}`} className="space-y-1 text-xs">
                    <div className="flex items-center justify-between gap-2">
                      <span className="min-w-0 truncate font-mono font-medium text-slate-900">
                        {m.provider}/{m.model}
                      </span>
                      <span className="shrink-0 font-mono tabular-nums text-slate-600">
                        {m.calls} 次{m.errors > 0 ? ` (${m.errors} 错)` : ""} · {formatDurationMs(m.avg_ms)} · ${m.cost.toFixed(4)}
                      </span>
                    </div>
                    <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-100">
                      <div className="h-full rounded-full bg-indigo-500" style={{ width: `${widthPct}%` }} />
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </Card>
      </section>

      {/* Trace Explorer */}
      <Card className="overflow-hidden">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 px-4 py-3">
          <div className="flex items-center gap-2">
            <Icon name="activity" size="sm" className="text-brand-600" />
            <h2 className="text-sm font-semibold text-slate-950">会话与任务执行链路明细</h2>
            {traces ? (
              <span className="text-xs text-slate-500 tabular-nums">共 {traces.total} 条</span>
            ) : null}
          </div>
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <select
              aria-label="请求类型"
              value={kind}
              onChange={(event) => {
                setKind(event.target.value as "all" | "chat" | "agent");
                setOffset(0);
              }}
              className="min-h-8 rounded-lg border border-slate-200 bg-white px-2 text-slate-800"
            >
              <option value="all">全部类型</option>
              <option value="chat">知识问答</option>
              <option value="agent">Agent 任务</option>
            </select>
            <select
              aria-label="耗时阈值"
              value={minLatencyMs ?? ""}
              onChange={(event) => {
                setMinLatencyMs(event.target.value ? Number(event.target.value) : null);
                setOffset(0);
              }}
              className="min-h-8 rounded-lg border border-slate-200 bg-white px-2 text-slate-800"
            >
              {SLOW_OPTIONS.map((opt) => (
                <option key={opt.label} value={opt.value ?? ""}>{opt.label}</option>
              ))}
            </select>
            <select
              aria-label="执行状态"
              value={statusFilter}
              onChange={(event) => {
                setStatusFilter(event.target.value);
                setOffset(0);
              }}
              className="min-h-8 rounded-lg border border-slate-200 bg-white px-2 text-slate-800"
            >
              <option value="all">全部状态</option>
              <option value="completed">正常</option>
              <option value="issues">失败或降级</option>
              <option value="processing">处理中</option>
              <option value="awaiting_approval">待审批</option>
              <option value="denied">已拒绝</option>
              <option value="cancelled">已取消</option>
              <option value="degraded">降级</option>
              <option value="failed">失败</option>
            </select>
            <label className="inline-flex min-h-8 cursor-pointer items-center gap-1.5 rounded-lg border border-slate-200 px-2.5 text-slate-700">
              <input
                type="checkbox"
                checked={failoverOnly}
                onChange={(event) => {
                  setFailoverOnly(event.target.checked);
                  setOffset(0);
                }}
              />
              <span>仅备选切换</span>
            </label>
            <input
              aria-label="搜索摘要或用户"
              type="search"
              value={searchInput}
              onChange={(event) => {
                setSearchInput(event.target.value);
                setOffset(0);
              }}
              placeholder="搜索摘要 / 用户…"
              className="min-h-8 w-44 rounded-lg border border-slate-200 px-2.5 text-xs text-slate-800 placeholder:text-slate-400"
            />
            {(kind !== "all" || minLatencyMs != null || statusFilter !== "all" || failoverOnly || searchInput) ? (
              <button
                type="button"
                onClick={resetTraceFilters}
                className="text-brand-700 hover:underline"
              >
                重置筛选
              </button>
            ) : null}
          </div>
        </div>

        {tracesQuery.isLoading ? (
          <div className="space-y-2 p-4">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
          </div>
        ) : tracesQuery.isError ? (
          <div className="p-4">
            <Alert variant="error">执行链路列表加载失败，请稍后重试。</Alert>
          </div>
        ) : !traces?.items.length ? (
          <div className="p-6">
            <EmptyState
              title="当前条件下没有执行记录"
              description="尝试放宽时间窗口或重置筛选条件。"
              iconType="search"
              action={<Button variant="secondary" size="sm" onClick={resetTraceFilters}>重置筛选</Button>}
            />
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[760px] text-left text-xs">
              <thead className="border-b border-slate-200 bg-slate-50/80 text-slate-500">
                <tr>
                  <th className="px-4 py-2.5 font-medium">时间</th>
                  <th className="px-3 py-2.5 font-medium">类型</th>
                  <th className="px-3 py-2.5 font-medium">摘要 / 归属</th>
                  <th className="px-3 py-2.5 font-medium">状态</th>
                  <th className="px-3 py-2.5 font-medium">耗时 / TTFT</th>
                  <th className="px-3 py-2.5 font-medium">步数与调用</th>
                  <th className="px-4 py-2.5 text-right font-medium">详情</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {traces.items.map((item) => (
                  <tr
                    key={`${item.kind}-${item.id}`}
                    className="cursor-pointer transition-colors hover:bg-slate-50/80"
                    onClick={() => setSelectedTrace(item)}
                  >
                    <td className="whitespace-nowrap px-4 py-2.5 font-mono text-[11px] text-slate-600">
                      {formatDateTime(item.created_at)}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2.5">
                      <StatusBadge variant={item.kind === "agent" ? "info" : "neutral"}>
                        {item.kind === "agent" ? "Agent" : "问答"}
                      </StatusBadge>
                      {item.is_demo ? <StatusBadge className="ml-1.5" variant="brand" dot={false}>演示</StatusBadge> : null}
                    </td>
                    <td className="max-w-[260px] px-3 py-2.5">
                      <p className="truncate font-medium text-slate-900" title={item.summary}>
                        {item.summary || "（无摘要）"}
                      </p>
                      <p className="truncate text-[11px] text-slate-500">
                        {item.workspace_name || "默认工作区"} · {item.user_email}
                      </p>
                    </td>
                    <td className="whitespace-nowrap px-3 py-2.5">
                      <div className="flex items-center gap-1.5">
                        <StatusBadge variant={traceStatusVariant(item.status)}>
                          {traceStatusLabel(item.status)}
                        </StatusBadge>
                        {item.kind === "chat" && item.failover_recorded === false && <span>切换未记录</span>}
                        {item.failover_count > 0 ? (
                          <StatusBadge variant="warning">切换 {item.failover_count}</StatusBadge>
                        ) : null}
                      </div>
                    </td>
                    <td className="whitespace-nowrap px-3 py-2.5 font-mono tabular-nums text-slate-800">
                      <span>{formatDurationMs(item.latency_ms)}</span>
                      <div className="text-xs text-slate-500">
                        {item.cost_usd == null ? "费用未知" : `$${item.cost_usd.toFixed(4)}`}
                        {!!item.reserved_cost_usd && ` · 预留 $${item.reserved_cost_usd.toFixed(4)}`}
                      </div>
                      {item.ttft_ms != null ? (
                        <span className="ml-1 text-[11px] text-slate-400">
                          (TTFT {formatDurationMs(item.ttft_ms)})
                        </span>
                      ) : null}
                    </td>
                    <td className="max-w-[200px] px-3 py-2.5 text-slate-600">
                      <p className="truncate">
                        {item.step_count} 步
                        {item.tools.length
                          ? ` · ${item.tools.slice(0, 2).map(agentToolLabel).join("、")}${item.tools.length > 2 ? "…" : ""}`
                          : item.models.length
                            ? ` · ${item.models[0]}`
                            : ""}
                      </p>
                    </td>
                    <td className="whitespace-nowrap px-4 py-2.5 text-right">
                      <button
                        type="button"
                        onClick={(event) => {
                          event.stopPropagation();
                          setSelectedTrace(item);
                        }}
                        className="font-medium text-brand-700 hover:underline"
                      >
                        查看链路
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {traces && traces.total > TRACE_PAGE_SIZE ? (
          <div className="flex items-center justify-between border-t border-slate-200 px-4 py-2.5 text-xs text-slate-600">
            <span className="tabular-nums">
              第 {offset + 1} - {Math.min(offset + TRACE_PAGE_SIZE, traces.total)} / {traces.total} 条
            </span>
            <div className="flex gap-2">
              <Button
                type="button"
                size="sm"
                variant="secondary"
                disabled={offset <= 0}
                onClick={() => setOffset((prev) => Math.max(0, prev - TRACE_PAGE_SIZE))}
              >
                上一页
              </Button>
              <Button
                type="button"
                size="sm"
                variant="secondary"
                disabled={offset + TRACE_PAGE_SIZE >= traces.total}
                onClick={() => setOffset((prev) => prev + TRACE_PAGE_SIZE)}
              >
                下一页
              </Button>
            </div>
          </div>
        ) : null}
      </Card>

      {/* Trace Detail Drawer */}
      <Drawer
        open={Boolean(selectedTrace)}
        title={selectedTrace?.kind === "agent" ? "Agent 执行步骤明细" : "问答执行链路瀑布图"}
        onClose={() => setSelectedTrace(null)}
      >
        <div className="space-y-4 p-4">
          {detailQuery.data?.is_demo ? <StatusBadge variant="brand" dot={false}>演示</StatusBadge> : null}
          {detailQuery.isLoading ? (
            <div className="space-y-3">
              <Skeleton className="h-16 w-full" />
              <Skeleton className="h-32 w-full" />
            </div>
          ) : detailQuery.isError ? (
            <Alert variant="error">详情加载失败，请稍后重试。</Alert>
          ) : detailQuery.data?.kind === "chat" ? (
            <>
              <div className="rounded-lg border border-slate-200 bg-slate-50/70 p-3 text-xs text-slate-600 space-y-1">
                <p>用户：{detailQuery.data.user_email} · 时间：{formatDateTime(detailQuery.data.created_at)}</p>
                <p>
                  核验状态：{detailQuery.data.verification_status || "—"}
                  {detailQuery.data.verification_reason ? ` / ${detailQuery.data.verification_reason}` : ""}
                </p>
              </div>
              {detailQuery.data.trace ? (
                <TraceWaterfall
                  trace={detailQuery.data.trace}
                  fallbackLatencyMs={detailQuery.data.latency_ms}
                  tokenIn={detailQuery.data.token_in}
                  tokenOut={detailQuery.data.token_out}
                  costUsd={detailQuery.data.cost_usd}
                />
              ) : (
                <Alert variant="info">
                  此消息未保存阶段瀑布图（总耗时 {formatDurationMs(detailQuery.data.latency_ms)}）。
                </Alert>
              )}
            </>
          ) : detailQuery.data?.kind === "agent" ? (
            <>
              <div className="rounded-lg border border-slate-200 bg-slate-50/70 p-3 text-xs space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium text-slate-900">任务输入</span>
                  <StatusBadge variant={agentStatusVariant(detailQuery.data.raw_status ?? detailQuery.data.status)}>
                    {agentStatusLabel(detailQuery.data.raw_status ?? detailQuery.data.status)}
                  </StatusBadge>
                </div>
                <p className="text-slate-700 break-words">{detailQuery.data.input}</p>
                <p className="text-slate-500">
                  用户：{detailQuery.data.user_email} · 总耗时 {formatDurationMs(detailQuery.data.total_duration_ms)} · 共 {detailQuery.data.steps.length} 步
                </p>
                <p>已结算 {detailQuery.data.cost_usd == null ? "未知" : `$${detailQuery.data.cost_usd.toFixed(4)}`} · 预留 ${(detailQuery.data.reserved_cost_usd ?? 0).toFixed(4)}</p>
                {detailQuery.data.error ? (
                  <p className="text-red-700">错误：{detailQuery.data.error}</p>
                ) : null}
              </div>
              <section className="space-y-2">
                <h3 className="text-xs font-semibold text-slate-700">工具调用时间线</h3>
                {(() => {
                  const maxStep = Math.max(
                    1,
                    ...detailQuery.data.steps.map((s) => s.duration_ms ?? 0),
                  );
                  return (
                    <ol className="space-y-2">
                      {detailQuery.data.steps.map((step) => {
                        const pct = step.duration_ms ? Math.max(4, Math.round((step.duration_ms / maxStep) * 100)) : 0;
                        return (
                          <li key={step.id} className="rounded-lg border border-slate-200 bg-white p-3 text-xs space-y-1.5">
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-medium text-slate-900">
                                {step.sequence}. {agentToolLabel(step.tool_name)}
                              </span>
                              <div className="flex items-center gap-1.5">
                                <span className="font-mono tabular-nums text-slate-600">
                                  {formatDurationMs(step.duration_ms)}
                                </span>
                                <StatusBadge variant={agentStatusVariant(step.status)}>
                                  {agentStatusLabel(step.status)}
                                </StatusBadge>
                              </div>
                            </div>
                            {pct > 0 ? (
                              <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-100">
                                <div className="h-full rounded-full bg-brand-500" style={{ width: `${pct}%` }} />
                              </div>
                            ) : null}
                            {Object.keys(step.arguments ?? {}).length > 0 ? (
                              <details className="text-slate-600">
                                <summary className="cursor-pointer text-[11px] text-slate-500">查看参数（已脱敏）</summary>
                                <pre className="mt-1 overflow-x-auto rounded bg-slate-50 p-2 font-mono text-[11px]">
                                  {JSON.stringify(step.arguments, null, 2)}
                                </pre>
                              </details>
                            ) : null}
                            {step.error ? <p className="text-red-700">{step.error}</p> : null}
                          </li>
                        );
                      })}
                    </ol>
                  );
                })()}
              </section>
            </>
          ) : null}
        </div>
      </Drawer>
    </main>
  );
}
