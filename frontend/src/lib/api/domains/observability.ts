import { apiGet } from "../transport";
import type { MessageTraceBody } from "../types";

export type ProviderRouteHealth = {
  provider: string;
  model: string;
  capability: string;
  purpose: string;
  route_hash: string;
  metadata_state: string;
  metadata_checked_at: number | null;
  circuit: {
    state: "closed" | "open" | "half_open_pending" | string;
    retry_after_seconds: number;
    recent_retryable_failures: number;
    backend: string;
  };
};

export type TrafficScope = "all" | "standard" | "demo";

export type ObservabilitySummary = {
  window_hours: number;
  overview: {
    total_requests: number;
    demo_requests?: number;
    chat_turns: number;
    agent_runs: number;
    failed_count: number;
    degraded_count: number;
    issue_rate: number | null;
    issue_denominator?: number;
    status_counts?: Record<string, number>;
    missing_trace_count?: number;
    missing_failover_count?: number;
    chat_cost_usd?: number;
    agent_cost_usd?: number;
    reserved_cost_usd?: number;
    unknown_agent_cost_count?: number;
    avg_latency_ms: number | null;
    p50_latency_ms: number | null;
    p95_latency_ms: number | null;
    avg_ttft_ms: number | null;
    failover_count: number;
    failover_turns: number;
    total_cost_usd: number;
  };
  stage_breakdown: Array<{
    name: string;
    label: string;
    count: number;
    avg_ms: number;
    p95_ms: number;
  }>;
  tool_breakdown: Array<{
    tool_name: string;
    calls: number;
    succeeded: number;
    failed: number;
    success_rate: number | null;
    avg_ms: number | null;
    p95_ms: number | null;
  }>;
  model_breakdown: Array<{
    provider: string;
    model: string;
    calls: number;
    errors: number;
    avg_ms: number;
    p95_ms: number;
    token_in: number;
    token_out: number;
    cost: number;
  }>;
  provider_routes: ProviderRouteHealth[];
};

export type ObservabilityTraceItem = {
  id: string;
  kind: "chat" | "agent";
  is_demo?: boolean;
  created_at: string;
  workspace_id: string | null;
  workspace_name: string;
  kb_name?: string;
  user_email: string;
  summary: string;
  status: "completed" | "degraded" | "failed" | string;
  raw_status?: string;
  latency_ms: number;
  ttft_ms: number | null;
  step_count: number;
  tools: string[];
  models: string[];
  failover_count: number;
  token_in: number;
  token_out: number;
  cost_usd: number | null;
  has_trace: boolean;
  failover_recorded?: boolean;
  reserved_cost_usd?: number;
};

export type ObservabilityTraceList = {
  total: number;
  items: ObservabilityTraceItem[];
};

export type ObservabilityTraceDetail =
  | {
      kind: "chat";
      is_demo?: boolean;
      id: string;
      conversation_id: string;
      created_at: string;
      user_email: string;
      status: string;
      latency_ms: number;
      token_in: number;
      token_out: number;
      cost_usd: number | null;
      verification_status: string | null;
      verification_reason: string | null;
      trace: MessageTraceBody | null;
    }
  | {
      kind: "agent";
      is_demo?: boolean;
      id: string;
      trace_id: string;
      cost_usd?: number | null;
      reserved_cost_usd?: number;
      raw_status?: string;
      created_at: string;
      user_email: string;
      status: string;
      input: string;
      error: string | null;
      total_duration_ms: number;
      steps: Array<{
        id: string;
        sequence: number;
        tool_name: string;
        status: string;
        duration_ms: number | null;
        arguments: Record<string, unknown>;
        error: string | null;
      }>;
    };

export function getObservabilitySummary(
  token: string,
  params: { hours?: number; workspaceId?: string; trafficScope?: TrafficScope },
  signal?: AbortSignal,
) {
  const query = new URLSearchParams();
  if (params.hours) query.set("hours", String(params.hours));
  if (params.workspaceId) query.set("workspace_id", params.workspaceId);
  if (params.trafficScope) query.set("traffic_scope", params.trafficScope);
  return apiGet<ObservabilitySummary>(`/admin/observability/summary?${query.toString()}`, token, signal);
}

export function listObservabilityTraces(
  token: string,
  params: {
    hours?: number;
    workspaceId?: string;
    trafficScope?: TrafficScope;
    kind?: "all" | "chat" | "agent";
    minLatencyMs?: number | null;
    status?: string;
    failoverOnly?: boolean;
    q?: string;
    limit?: number;
    offset?: number;
  },
  signal?: AbortSignal,
) {
  const query = new URLSearchParams();
  if (params.hours) query.set("hours", String(params.hours));
  if (params.workspaceId) query.set("workspace_id", params.workspaceId);
  if (params.trafficScope) query.set("traffic_scope", params.trafficScope);
  if (params.kind && params.kind !== "all") query.set("kind", params.kind);
  if (params.minLatencyMs != null && params.minLatencyMs > 0) {
    query.set("min_latency_ms", String(params.minLatencyMs));
  }
  if (params.status && params.status !== "all") query.set("status", params.status);
  if (params.failoverOnly) query.set("failover_only", "true");
  if (params.q?.trim()) query.set("q", params.q.trim());
  if (params.limit != null) query.set("limit", String(params.limit));
  if (params.offset != null) query.set("offset", String(params.offset));
  return apiGet<ObservabilityTraceList>(`/admin/observability/traces?${query.toString()}`, token, signal);
}

export function getObservabilityTraceDetail(
  token: string,
  kind: "chat" | "agent",
  id: string,
  signal?: AbortSignal,
) {
  return apiGet<ObservabilityTraceDetail>(
    `/admin/observability/traces/${encodeURIComponent(kind)}/${encodeURIComponent(id)}`,
    token,
    signal,
  );
}
