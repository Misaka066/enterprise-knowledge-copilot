import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { TraceWaterfall, formatDurationMs } from "./trace-waterfall";
import type { MessageTraceBody } from "@/lib/api/types";

const sampleTrace: MessageTraceBody = {
  trace_version: 1,
  route: "simple",
  path: "rag",
  question: { planned: "VPN 故障如何处理", resolution: "direct" },
  retrieval: [],
  context: { packed: [], dropped: [] },
  verification: {
    status: "supported",
    reason: "supported",
    coverage: "complete",
    mode: "llm_batch",
    degraded_reason: null,
    claims_total: 1,
    claims_supported: 1,
    claims: [],
    removed_claim_sha256: [],
    cited_chunk_ids: [],
  },
  calls: { model_calls: 2, call_limit: 4, by_purpose: { generation: 1, verifier: 1 }, corrections: 0 },
  total_latency_ms: 1850,
  ttft_ms: 420,
  stages: [
    { name: "retrieval", label: "混合检索与重排", start_ms: 0, duration_ms: 350, status: "ok" },
    { name: "generation", label: "模型生成回答", start_ms: 350, duration_ms: 1200, status: "ok" },
    { name: "verification", label: "引用核验", start_ms: 1550, duration_ms: 300, status: "ok" },
  ],
  invocations: [
    {
      purpose: "generation",
      capability: "llm",
      provider: "deepseek",
      model: "deepseek-chat",
      route_id: null,
      attempt: 1,
      latency_ms: 1200,
      ttft_ms: 420,
      token_in: 420,
      token_out: 180,
      cost: 0.0018,
      status: "completed",
    },
  ],
  failover_count: 1,
  failover_events: [
    {
      capability: "llm",
      from: "openai/gpt-4o",
      to: "deepseek/deepseek-chat",
      reason: "upstream_timeout",
      offset_ms: 350,
    },
  ],
};

describe("TraceWaterfall", () => {
  it("formats durations cleanly across ms and seconds", () => {
    expect(formatDurationMs(null)).toBe("—");
    expect(formatDurationMs(340)).toBe("340ms");
    expect(formatDurationMs(1850)).toBe("1.85s");
    expect(formatDurationMs(12450)).toBe("12.4s");
  });

  it("renders stage waterfall, bottleneck hint, failover banner, and invocations", () => {
    render(<TraceWaterfall trace={sampleTrace} tokenIn={420} tokenOut={180} costUsd={0.0018} />);
    expect(screen.getByText("1.85s")).toBeInTheDocument();
    expect(screen.getByText("420ms")).toBeInTheDocument();
    expect(screen.getByText(/混合检索与重排/)).toBeInTheDocument();
    expect(screen.getAllByText(/1\.20s/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/主要耗时：模型生成回答/)).toBeInTheDocument();
    expect(screen.getByText(/本轮触发 1 次备选供应商自动切换/)).toBeInTheDocument();
    expect(screen.getByText(/deepseek \/ deepseek-chat/)).toBeInTheDocument();
    expect(screen.getByText("成功")).toBeInTheDocument();
  });
});
