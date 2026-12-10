"use client";

import { FormEvent, useState } from "react";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { TrialRetrievalResult } from "@/lib/api/types";

type TrialRetrievalPanelProps = {
  versionNo: number;
  onRun: (query: string) => Promise<TrialRetrievalResult>;
};

/**
 * Owner-only sample retrieval against an indexed, unpublished version. The
 * candidate version stands in for the current one in this call only; ordinary
 * users keep seeing the published content until the owner publishes.
 */
export function TrialRetrievalPanel({ versionNo, onRun }: TrialRetrievalPanelProps) {
  const [query, setQuery] = useState("");
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<TrialRetrievalResult | null>(null);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = query.trim();
    if (!trimmed || running) return;
    setRunning(true);
    setError("");
    try {
      setResult(await onRun(trimmed));
    } catch (err) {
      setError(err instanceof Error ? err.message : "试问失败");
    } finally {
      setRunning(false);
    }
  }

  return (
    <section aria-labelledby={`trial-${versionNo}-title`} className="min-w-0 space-y-3 rounded-lg border border-slate-200 bg-slate-50 p-3 [overflow-wrap:anywhere]">
      <div>
        <h5 id={`trial-${versionNo}-title`} className="text-sm font-semibold text-slate-900">试问 v{versionNo}</h5>
        <p className="mt-1 text-xs text-slate-600">用样例问题检索候选版本，确认关键片段能被命中后再发布。试问只对你可见，不影响普通用户当前看到的内容。</p>
      </div>
      <form onSubmit={submit} className="flex flex-col gap-2 sm:flex-row sm:items-end">
        <Input
          label="样例问题"
          value={query}
          placeholder="例如：差旅报销上限是多少"
          maxLength={2000}
          disabled={running}
          onChange={(event) => setQuery(event.target.value)}
        />
        <Button type="submit" size="sm" loading={running} disabled={!query.trim()}>运行检索</Button>
      </form>
      {error ? <Alert variant="error">{error}</Alert> : null}
      {result ? (
        <div className="space-y-2">
          <p className="text-xs text-slate-700">
            共 {result.candidates.length} 条结果，其中 <strong className="font-semibold text-slate-950">{result.preview_hits}</strong> 条来自候选版本 v{versionNo}。
            {result.candidates.length > 0 && result.preview_hits === 0 ? " 候选版本没有命中，建议先检查分段或修正内容。" : ""}
          </p>
          {result.candidates.length === 0 ? <p className="text-xs text-slate-600">没有检索到相关片段。</p> : (
            <ol className="divide-y divide-slate-200 rounded-lg border border-slate-200 bg-white">
              {result.candidates.map((candidate, index) => (
                <li key={candidate.chunk_id} className={`p-3 text-xs ${candidate.from_preview_version ? "bg-brand-50" : ""}`}>
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-slate-600">
                    <span className="font-medium text-slate-800">#{index + 1}</span>
                    <span className={`rounded px-1.5 py-0.5 font-medium ${candidate.from_preview_version ? "bg-brand-100 text-brand-800" : "bg-slate-100 text-slate-700"}`}>
                      {candidate.from_preview_version ? `候选版本 v${versionNo}` : "已发布内容"}
                    </span>
                    {candidate.heading_path ? <span className="min-w-0">{candidate.heading_path}</span> : null}
                    {candidate.page_from ? <span>第 {candidate.page_from} 页</span> : null}
                    <span>得分 {candidate.rerank_score ? candidate.rerank_score.toFixed(3) : candidate.score.toFixed(3)}</span>
                  </div>
                  <p className="mt-1 whitespace-pre-wrap leading-5 text-slate-700">{candidate.snippet}</p>
                </li>
              ))}
            </ol>
          )}
        </div>
      ) : null}
    </section>
  );
}
