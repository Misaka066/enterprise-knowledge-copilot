"use client";

import { useEffect, useState } from "react";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { scoringCoverageOf, scoringCoverageText } from "@/features/eval/evidence";
import type { EvalRun } from "@/lib/api/types";

export type PreviewEvalActions = {
  /** The latest pre-publish run of this version, if any. */
  latest: (versionId: string) => Promise<EvalRun | null>;
  /** Run the knowledge base's evaluation questions with this version served. */
  run: (versionId: string) => Promise<EvalRun>;
};

function formatMetric(value: number | null | undefined) {
  return value == null || Number.isNaN(value) ? "-" : value.toFixed(3);
}

function formatDelta(value: number | undefined) {
  if (value === undefined || Number.isNaN(value)) return "-";
  return (value > 0 ? "+" : "") + value.toFixed(3);
}

/**
 * W-05: before publishing, re-run the evaluation questions (retrieval only)
 * with this pending version standing in for the current one, and compare
 * with the latest ordinary run. The run never becomes a baseline.
 */
export function PreviewEvalPanel({ versionId, versionNo, actions }: {
  versionId: string;
  versionNo: number;
  actions: PreviewEvalActions;
}) {
  const [run, setRun] = useState<EvalRun | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    actions.latest(versionId).then((value) => { if (active) setRun(value); }).catch(() => undefined);
    return () => { active = false; };
    // Load once per version; the actions object is recreated on each render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [versionId]);

  async function start() {
    setBusy(true);
    setError("");
    try {
      setRun(await actions.run(versionId));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "发布前评测失败");
    } finally {
      setBusy(false);
    }
  }

  const coverage = run ? scoringCoverageOf(run) : null;
  const deltas = run?.comparison?.baseline_available ? run.comparison.deltas : null;

  return (
    <section aria-label="发布前评测" className="space-y-2 rounded-lg border border-slate-200 bg-slate-50 p-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h5 className="font-semibold text-slate-950">v{versionNo} 发布前评测</h5>
          <p className="mt-0.5 text-xs text-slate-600">用 v{versionNo} 替换当前版本，只做检索评测；结果不进入基线比较。</p>
        </div>
        <Button type="button" size="sm" variant="secondary" loading={busy} onClick={() => void start()}>运行发布前评测</Button>
      </div>
      {error ? <Alert variant="error">{error}</Alert> : null}
      {run ? (
        <div className="space-y-1 text-xs text-slate-700">
          <p>{new Date(run.created_at).toLocaleString("zh-CN")} · Hit@K {formatMetric(run.hit_at_k)} · Recall@K {formatMetric(run.recall_at_k)}{deltas ? `（相对最近一次正式评测 ${formatDelta(deltas.recall_at_k)}）` : "（还没有可对比的正式评测）"}</p>
          {coverage ? <p>{scoringCoverageText(coverage)}</p> : null}
          {coverage && coverage.unscorable > 0 ? <p className="text-amber-700">有题目的证据锚点在 v{versionNo} 里找不到，发布后这些题会无法计分，请确认是内容有意修改还是遗漏。</p> : null}
        </div>
      ) : <p className="text-xs text-slate-600">这个版本还没有做过发布前评测。</p>}
    </section>
  );
}
