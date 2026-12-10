import type { ExperienceMetrics } from "@/lib/api/types";

// O-03: a rate is shown with the population it was measured on; an empty
// population reads "无数据" instead of 0%.
export function formatRatio(ratio: { numerator: number; denominator: number; rate: number | null }, unit = "条"): string {
  if (ratio.rate === null || ratio.denominator === 0) return `无数据（0 ${unit}）`;
  return `${Math.round(ratio.rate * 100)}%（${ratio.numerator}/${ratio.denominator} ${unit}）`;
}

export function experienceMetricItems(experience: ExperienceMetrics): Array<[string, string]> {
  const resolution = experience.resolution;
  const outcome = experience.business_outcome;
  return [
    ["问答量", String(experience.question_count)],
    ["核验通过率", formatRatio(experience.verified_answer_rate)],
    ["无资料拒答", formatRatio(experience.no_context)],
    ["用户评价有帮助", formatRatio(experience.helpful, "条评价")],
    ["反馈覆盖率", experience.feedback_coverage.rate === null ? "无数据" : `${Math.round(experience.feedback_coverage.rate * 100)}%（${experience.feedback_coverage.covered}/${experience.feedback_coverage.answers}，评价 ${experience.feedback_coverage.ratings}、报告 ${experience.feedback_coverage.reports}）`],
    ["问题解决情况", `已解决 ${resolution.resolved} · 处理中 ${resolution.reported_unresolved} · 已关闭 ${resolution.dismissed} · 评价有帮助 ${resolution.rated_useful} · 评价没解决 ${resolution.rated_not_useful} · 未知 ${resolution.unknown}`],
    ["任务执行成功率", formatRatio(experience.agent_execution_success, "次运行")],
    ["业务结果", `已确认解决 ${outcome.confirmed_resolved} · 工单仍开放 ${outcome.open} · 未知 ${outcome.unknown}（${outcome.completed_runs}/${outcome.runs} 次运行完成）`],
    ["中位延迟", String(experience.median_latency_ms) + "ms"],
    ["待审批", String(experience.pending_approval_count)],
  ];
}
