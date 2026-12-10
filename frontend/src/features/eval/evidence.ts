import type { EvalQuestion, EvalRun, EvalScoringCoverage, EvidenceAnchor } from "@/lib/api/types";

/** W-05: a document anchor, as opposed to an imported suite's plain quote. */
export function documentAnchors(question: EvalQuestion): EvidenceAnchor[] {
  return (question.evidence_anchors ?? []).filter(
    (anchor): anchor is EvidenceAnchor => typeof anchor !== "string",
  );
}

export type AnnotationSummary = { label: string; tone: "ok" | "legacy" | "pending" | "none" };

/** How a question's gold evidence is recorded, and whether it survives re-indexing. */
export function annotationSummary(question: EvalQuestion): AnnotationSummary {
  const anchors = documentAnchors(question);
  if (anchors.length > 0) return { label: `${anchors.length} 个原文锚点`, tone: "ok" };
  const chunkIds = question.expected_chunk_ids ?? [];
  if (chunkIds.length > 0) return { label: `${chunkIds.length} 个片段 ID（重建索引后失效）`, tone: "legacy" };
  if (question.question_type === "refusal") return { label: "拒答题，无需证据", tone: "none" };
  return { label: "待补标注，不计入召回", tone: "pending" };
}

export const unscorableReasonLabels: Record<string, string> = {
  anchor_document_not_served: "锚点所在文档当前不在用",
  anchor_quote_not_found: "当前版本里找不到锚点原文",
  anchor_ambiguous: "锚点原文太短，匹配到过多片段",
  anchor_invalid: "锚点格式无效",
  legacy_chunk_ids_not_served: "参考片段已被重建或替换",
};

export function scoringCoverageOf(run: EvalRun): EvalScoringCoverage | null {
  const value = run.detail?.scoring_coverage;
  return value && typeof value === "object" ? (value as EvalScoringCoverage) : null;
}

export function isPreviewRun(run: EvalRun): boolean {
  return run.config?.preview === true;
}

export function previewVersionIds(run: EvalRun): string[] {
  const value = run.config?.preview_version_ids;
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

/** One line: what was scored, what could not be and why. */
export function scoringCoverageText(coverage: EvalScoringCoverage): string {
  const parts = [`计分 ${coverage.scored}/${coverage.questions} 题`];
  if (coverage.unscorable > 0) {
    const reasons = Object.entries(coverage.unscorable_reasons)
      .map(([reason, count]) => `${unscorableReasonLabels[reason] ?? reason} ${count}`)
      .join("，");
    parts.push(`无法计分 ${coverage.unscorable} 题（${reasons}）`);
  }
  if (coverage.unannotated > 0) parts.push(`待补标注 ${coverage.unannotated} 题`);
  return parts.join("；");
}
