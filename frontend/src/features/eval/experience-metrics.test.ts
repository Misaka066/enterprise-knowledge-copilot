import { describe, expect, it } from "vitest";
import { experienceMetricItems, formatRatio } from "./experience-metrics";
import type { ExperienceMetrics } from "@/lib/api/types";

const metrics: ExperienceMetrics = {
  workspace_id: "workspace",
  window: { date_from: "2026-09-01", date_to: "2026-09-22" },
  question_count: 7,
  verified_answer_rate: { numerator: 6, denominator: 7, rate: 6 / 7 },
  no_context: { numerator: 1, denominator: 7, rate: 1 / 7 },
  helpful: { numerator: 1, denominator: 3, rate: 1 / 3 },
  feedback_coverage: { answers: 7, ratings: 3, reports: 3, covered: 6, rate: 6 / 7 },
  resolution: { answers: 7, resolved: 1, reported_unresolved: 2, dismissed: 1, rated_useful: 1, rated_not_useful: 1, unknown: 1 },
  agent_execution_success: { numerator: 0, denominator: 0, rate: null },
  business_outcome: { runs: 0, completed_runs: 0, confirmed_resolved: 0, open: 0, unknown: 0 },
  median_latency_ms: 120,
  pending_approval_count: 0,
};

describe("experience metric presentation", () => {
  it("prints every rate with its numerator and denominator", () => {
    expect(formatRatio(metrics.verified_answer_rate)).toBe("86%（6/7 条）");
    expect(formatRatio(metrics.helpful, "条评价")).toBe("33%（1/3 条评价）");
  });

  it("shows an empty population as no data instead of 0%", () => {
    expect(formatRatio(metrics.agent_execution_success, "次运行")).toBe("无数据（0 次运行）");
  });

  it("names the measurement, not a business outcome, and keeps unknown separate", () => {
    const items = Object.fromEntries(experienceMetricItems(metrics));
    expect(items["核验通过率"]).toBe("86%（6/7 条）");
    expect(items["可靠回答"]).toBeUndefined();
    expect(items["问题解决情况"]).toContain("未知 1");
    expect(items["问题解决情况"]).toContain("已解决 1");
    expect(items["反馈覆盖率"]).toContain("6/7");
    expect(items["业务结果"]).toContain("未知 0");
  });
});
