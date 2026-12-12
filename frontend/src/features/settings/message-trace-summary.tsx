"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { TraceWaterfall } from "@/components/trace-waterfall";
import { getFeedbackCaseTrace } from "@/lib/api/domains/feedback-cases";
import { ApiError } from "@/lib/api/transport";
import type { MessageTraceBody } from "@/lib/api/types";

const dropReasonLabels: Record<string, string> = {
  chunk_limit: "超过片段数上限",
  prompt_budget: "超出提示词预算",
  neighbor_seed_not_packed: "所属命中片段未装入",
  empty_content: "内容为空",
  not_selected: "未被选中",
};

const roundLabels: Record<string, string> = { initial: "首轮检索", corrective: "纠正检索" };

function score(value: number | null) {
  return value == null ? "-" : value.toFixed(3);
}

function counts(items: string[]): string {
  const tally = new Map<string, number>();
  for (const item of items) tally.set(item, (tally.get(item) ?? 0) + 1);
  return [...tally].map(([key, count]) => `${dropReasonLabels[key] ?? key} ${count}`).join("，");
}

/**
 * G-11: how the reported answer was produced. The trace holds ids, ranks,
 * scores and hashes only; the planned question is already redacted.
 */
export function MessageTraceSummary({ token, caseId }: { token: string; caseId: string }) {
  const [trace, setTrace] = useState<MessageTraceBody | null>(null);
  const [state, setState] = useState<"idle" | "loading" | "missing" | "error">("idle");

  async function load() {
    setState("loading");
    try {
      setTrace((await getFeedbackCaseTrace(token, caseId)).trace);
      setState("idle");
    } catch (reason) {
      setState(reason instanceof ApiError && reason.status === 404 ? "missing" : "error");
    }
  }

  if (!trace) {
    return (
      <section className="space-y-2 rounded-lg border border-slate-200 bg-white p-4 text-sm">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="font-semibold text-slate-950">执行记录</h3>
          <Button type="button" size="sm" variant="secondary" loading={state === "loading"} onClick={() => void load()}>查看执行记录</Button>
        </div>
        {state === "missing" ? <p className="text-xs text-slate-600">这条回答没有执行记录：它早于该功能，或已超过保留期。</p> : null}
        {state === "error" ? <p className="text-xs text-red-700">执行记录加载失败，请稍后重试。</p> : null}
      </section>
    );
  }

  const claims = trace.verification.claims;
  const unsupported = claims.filter((claim) => claim.verdict !== "supported").length;
  const hasWaterfall = Boolean(
    trace.stages?.length || trace.invocations?.length || trace.failover_events?.length,
  );
  return (
    <section aria-label="执行记录" className="space-y-3 rounded-lg border border-slate-200 bg-white p-4 text-sm">
      <h3 className="font-semibold text-slate-950">执行记录</h3>
      {hasWaterfall ? <TraceWaterfall trace={trace} /> : null}
      <dl className="grid gap-2 text-xs text-slate-700 sm:grid-cols-2">
        <div><dt className="text-slate-500">实际检索的问题（已脱敏）</dt><dd className="text-slate-950">{trace.question.planned || "（无）"}{trace.question.resolution ? ` · ${trace.question.resolution}` : ""}</dd></div>
        <div><dt className="text-slate-500">路径</dt><dd>{trace.route} / {trace.path}</dd></div>
        <div><dt className="text-slate-500">核验</dt><dd>{trace.verification.status} / {trace.verification.reason}{trace.verification.degraded_reason ? `（降级：${trace.verification.degraded_reason}）` : ""}</dd></div>
        <div><dt className="text-slate-500">断言</dt><dd>{claims.length} 条交付，{unsupported} 条未获支持，{trace.verification.removed_claim_sha256.length} 条被删去</dd></div>
        <div><dt className="text-slate-500">装入上下文</dt><dd>{trace.context.packed.length} 个片段{trace.context.dropped.length ? `；未装入 ${trace.context.dropped.length} 个（${counts(trace.context.dropped.map((item) => item.reason))}）` : ""}</dd></div>
        {trace.calls && <div><dt className="text-slate-500">模型调用</dt><dd>{trace.calls.model_calls ?? "-"}/{trace.calls.call_limit ?? "-"}（{Object.entries(trace.calls.by_purpose).map(([purpose, count]) => `${purpose} ${count}`).join("，") || "无"}），纠正 {trace.calls.corrections} 次</dd></div>}
      </dl>
      {trace.retrieval.map((round) => (
        <details key={round.round} className="text-xs text-slate-700">
          <summary className="cursor-pointer">{roundLabels[round.round] ?? round.round}：{round.queries.length} 个子查询，{round.candidates.length} 个候选</summary>
          <ul className="mt-2 space-y-1 font-mono">
            {round.candidates.slice(0, 10).map((candidate) => (
              <li key={candidate.chunk_id}>#{candidate.rank} {candidate.chunk_id.slice(0, 8)} · 向量 {score(candidate.vector_score)} · 关键词 {score(candidate.keyword_score)} · 融合 {score(candidate.fusion_score)} · 重排 {score(candidate.rerank_score)}{candidate.neighbor_of ? " · 邻接" : ""}</li>
            ))}
          </ul>
        </details>
      ))}
    </section>
  );
}
