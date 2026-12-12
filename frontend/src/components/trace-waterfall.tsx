"use client";

import type { MessageTraceBody } from "@/lib/api/types";
import { StatusBadge } from "@/components/ui/status-badge";

const PURPOSE_LABELS: Record<string, string> = {
  router: "意图路由",
  query_rewrite: "查询改写",
  generation: "回答生成",
  chat: "回答生成",
  verifier: "引用核验",
  regenerate: "回答重生成",
  embedding: "向量化",
  rerank: "结果精排",
  agent_planner: "Agent 规划",
  memory_extract: "记忆抽取",
  memory_match: "记忆匹配",
};

const STAGE_COLORS: Record<string, string> = {
  intent_route: "bg-sky-500",
  query_plan: "bg-indigo-500",
  retrieval: "bg-cyan-600",
  context_pack: "bg-teal-500",
  generation: "bg-brand-600",
  verification: "bg-emerald-600",
  corrective_retrieval: "bg-amber-500",
  regenerate: "bg-orange-500",
};

const DROP_REASON_LABELS: Record<string, string> = {
  chunk_limit: "超过片段数上限",
  prompt_budget: "超出提示词预算",
  neighbor_seed_not_packed: "所属命中片段未装入",
  empty_content: "内容为空",
  not_selected: "未被选中",
};

export function formatDurationMs(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(ms >= 10_000 ? 1 : 2)}s`;
}

export function TraceWaterfall({
  trace,
  fallbackLatencyMs,
  tokenIn,
  tokenOut,
  costUsd,
}: {
  trace: MessageTraceBody;
  fallbackLatencyMs?: number | null;
  tokenIn?: number | null;
  tokenOut?: number | null;
  costUsd?: number | null;
}) {
  const stages = trace.stages ?? [];
  const invocations = trace.invocations ?? [];
  const failovers = trace.failover_events ?? [];
  const computedSpanMax = stages.reduce((max, s) => Math.max(max, s.start_ms + s.duration_ms), 0);
  const totalMs = Math.max(
    trace.total_latency_ms ?? 0,
    fallbackLatencyMs ?? 0,
    computedSpanMax,
  );
  const scaleDenom = Math.max(1, totalMs);
  const slowestStage = stages.length
    ? stages.reduce((best, cur) => (cur.duration_ms > best.duration_ms ? cur : best), stages[0])
    : null;

  return (
    <div className="space-y-4 text-sm">
      <dl className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <div className="rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2">
          <dt className="text-[11px] text-slate-500">总耗时</dt>
          <dd className="mt-0.5 font-mono text-sm font-semibold tabular-nums text-slate-950">
            {formatDurationMs(totalMs || null)}
          </dd>
        </div>
        <div className="rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2">
          <dt className="text-[11px] text-slate-500">首字延迟 (TTFT)</dt>
          <dd className="mt-0.5 font-mono text-sm font-semibold tabular-nums text-slate-950">
            {formatDurationMs(trace.ttft_ms)}
          </dd>
        </div>
        <div className="rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2">
          <dt className="text-[11px] text-slate-500">模型调用 / 纠正</dt>
          <dd className="mt-0.5 font-mono text-sm font-semibold tabular-nums text-slate-950">
            {trace.calls?.model_calls ?? (invocations.length || "未记录")} 次
            {trace.calls?.corrections ? ` · 纠正 ${trace.calls.corrections}` : ""}
          </dd>
        </div>
        <div className="rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2">
          <dt className="text-[11px] text-slate-500">Token / 费用</dt>
          <dd className="mt-0.5 font-mono text-xs font-semibold tabular-nums text-slate-950">
            {tokenIn != null || tokenOut != null ? `${tokenIn ?? 0} / ${tokenOut ?? 0}` : "—"}
            {costUsd != null ? ` · $${costUsd.toFixed(4)}` : ""}
          </dd>
        </div>
      </dl>

      {trace.failover_count == null && !failovers.length && (
        <p className="text-xs text-slate-500">这条记录未采集供应商切换信息。</p>
      )}
      {failovers.length > 0 ? (
        <div className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2.5 text-xs text-amber-950">
          <p className="font-semibold">本轮触发 {failovers.length} 次备选供应商自动切换</p>
          <ul className="mt-1.5 space-y-1 font-mono">
            {failovers.map((ev, idx) => (
              <li key={idx}>
                [{ev.capability}] {ev.from} → {ev.to}（{ev.reason}）
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      <section aria-label="阶段耗时瀑布流" className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <h4 className="text-xs font-semibold text-slate-800">执行流程与阶段耗时</h4>
          {slowestStage && totalMs > 0 ? (
            <span className="text-[11px] text-slate-500">
              主要耗时：{slowestStage.label}（{Math.round((slowestStage.duration_ms / totalMs) * 100)}%）
            </span>
          ) : null}
        </div>
        {stages.length > 0 ? (
          <ol className="space-y-2 rounded-lg border border-slate-200 bg-white p-3">
            {stages.map((stage, idx) => {
              const leftPct = Math.min(96, Math.max(0, (stage.start_ms / scaleDenom) * 100));
              const widthPct = Math.max(2, Math.min(100 - leftPct, (stage.duration_ms / scaleDenom) * 100));
              const barColor =
                stage.status === "failed"
                  ? "bg-red-500"
                  : stage.status === "degraded"
                    ? "bg-amber-500"
                    : (STAGE_COLORS[stage.name] ?? "bg-slate-500");
              return (
                <li key={`${stage.name}-${idx}`} className="space-y-1">
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <span className="min-w-0 truncate font-medium text-slate-800">
                      {idx + 1}. {stage.label}{stage.round && stage.round > 1 ? ` · 第 ${stage.round} 轮` : ""}
                      {stage.status === "skipped" ? " · 跳过" : stage.status === "failed" ? " · 失败" : stage.status === "degraded" ? " · 降级" : ""}
                    </span>
                    <span className="shrink-0 font-mono tabular-nums text-slate-600">
                      {formatDurationMs(stage.duration_ms)}
                    </span>
                  </div>
                  <div className="relative h-2.5 w-full overflow-hidden rounded-full bg-slate-100">
                    <div
                      className={`absolute top-0 h-full rounded-full ${barColor}`}
                      style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
                    />
                  </div>
                </li>
              );
            })}
          </ol>
        ) : (
          <p className="rounded-lg border border-dashed border-slate-200 px-3 py-2 text-xs text-slate-500">
            此条历史记录早于阶段耗时采集，仅保留路径（{trace.route} / {trace.path}）与检索汇总。
          </p>
        )}
      </section>

      {invocations.length > 0 ? (
        <section aria-label="模型调用明细" className="space-y-2">
          <h4 className="text-xs font-semibold text-slate-800">模型与重排调用明细（{invocations.length}）</h4>
          <div className="app-scroller overflow-x-auto rounded-lg border border-slate-200 bg-white">
            <table className="w-full min-w-[26rem] text-left text-xs">
              <thead className="border-b border-slate-200 bg-slate-50 text-slate-600">
                <tr>
                  <th className="px-2.5 py-2">用途</th>
                  <th className="px-2.5 py-2">供应商 / 模型</th>
                  <th className="px-2.5 py-2 text-right">耗时</th>
                  <th className="px-2.5 py-2 text-right">Token</th>
                  <th className="px-2.5 py-2 text-right">状态</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {invocations.map((inv, idx) => (
                  <tr key={idx}>
                    <td className="whitespace-nowrap px-2.5 py-2 text-slate-800">
                      {PURPOSE_LABELS[inv.purpose] ?? inv.purpose}
                      {inv.attempt > 1 ? <span className="ml-1 text-[11px] text-amber-700">#{inv.attempt}</span> : null}
                    </td>
                    <td className="max-w-[14rem] truncate px-2.5 py-2 font-mono text-slate-700" title={`${inv.provider ?? ""}/${inv.model ?? ""}`}>
                      {inv.provider ?? "-"} / {inv.model ?? "-"}
                    </td>
                    <td className="whitespace-nowrap px-2.5 py-2 text-right font-mono tabular-nums text-slate-700">
                      {formatDurationMs(inv.latency_ms)}
                    </td>
                    <td className="whitespace-nowrap px-2.5 py-2 text-right font-mono tabular-nums text-slate-600">
                      {inv.token_in}/{inv.token_out}
                    </td>
                    <td className="whitespace-nowrap px-2.5 py-2 text-right">
                      <StatusBadge
                        variant={inv.status === "completed" || inv.status === "ok" ? "success" : "error"}
                        dot={false}
                      >
                        {inv.status === "completed" || inv.status === "ok" ? "成功" : inv.status}
                      </StatusBadge>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      ) : null}

      <details className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs text-slate-700">
        <summary className="cursor-pointer font-medium text-slate-800">
          检索与核验诊断（装入 {trace.context.packed.length} 段 · 核验 {trace.verification.status}）
        </summary>
        <dl className="mt-2.5 grid gap-2 sm:grid-cols-2">
          <div>
            <dt className="text-slate-500">规划后问题（已脱敏）</dt>
            <dd className="text-slate-900">{trace.question.planned || "（无）"}</dd>
          </div>
          <div>
            <dt className="text-slate-500">路径 / 核验原因</dt>
            <dd>
              {trace.route} / {trace.path} · {trace.verification.reason}
            </dd>
          </div>
          <div>
            <dt className="text-slate-500">检索轮次</dt>
            <dd>
              {trace.retrieval.map((r) => `${r.round}(${r.candidates.length} 候选)`).join(" → ") || "无"}
            </dd>
          </div>
          <div>
            <dt className="text-slate-500">上下文装入 / 丢弃</dt>
            <dd>
              装入 {trace.context.packed.length} 段
              {trace.context.dropped.length
                ? `；未装入 ${trace.context.dropped.length} 段（${Array.from(
                    new Set(trace.context.dropped.map((d) => DROP_REASON_LABELS[d.reason] ?? d.reason)),
                  ).join("、")}）`
                : ""}
            </dd>
          </div>
        </dl>
      </details>
    </div>
  );
}
