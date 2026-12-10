import type { AgentRun, AgentRunStreamEvent, AgentRunSummary } from "../types";
import { apiGet, apiPost, requestStream, streamJsonEvents } from "../transport";

export async function getAgentRun(token: string, runId: string, signal?: AbortSignal): Promise<AgentRun> {
  return apiGet<AgentRun>(`/agent-runs/${runId}`, token, signal);
}

export async function listAgentRuns(
  token: string,
  options: {
    knowledgeBaseId?: string;
    workspaceId?: string;
    q?: string;
    status?: AgentRun["status"];
    pendingApprovalFor?: boolean;
    limit?: number;
    offset?: number;
  } = {},
  signal?: AbortSignal,
): Promise<AgentRunSummary[]> {
  const params = new URLSearchParams();
  if (options.knowledgeBaseId) params.set("knowledge_base_id", options.knowledgeBaseId);
  if (options.workspaceId) params.set("workspace_id", options.workspaceId);
  if (options.q) params.set("q", options.q);
  if (options.status) params.set("status", options.status);
  if (options.pendingApprovalFor) params.set("pending_approval_for", "true");
  if (options.limit != null) params.set("limit", String(options.limit));
  if (options.offset != null) params.set("offset", String(options.offset));
  const query = params.toString();
  return apiGet<AgentRunSummary[]>(`/agent-runs${query ? `?${query}` : ""}`, token, signal);
}

export async function decideAgentApproval(
  token: string,
  runId: string,
  approvalId: string,
  decision: "approved" | "rejected",
): Promise<AgentRun> {
  return apiPost<AgentRun>(
    `/agent-runs/${runId}/approvals/${approvalId}`,
    { decision },
    token,
  );
}

export async function cancelAgentRun(token: string, runId: string): Promise<AgentRun> {
  return apiPost<AgentRun>(`/agent-runs/${runId}/cancel`, {}, token);
}

export async function streamAgentRun(
  token: string,
  kbId: string,
  payload: { question: string },
  onEvent?: (event: AgentRunStreamEvent) => void,
  signal?: AbortSignal,
): Promise<AgentRun> {
  const res = await requestStream(`/knowledge-bases/${kbId}/agent-runs`, payload, {
    token,
    signal,
    errorMessage: "启动 IT 服务台任务失败",
  });
  let runId = "";

  for await (const event of streamJsonEvents<AgentRunStreamEvent>(res)) {
    if ("run_id" in event) runId = event.run_id;
    onEvent?.(event);
  }

  if (!runId) throw new Error("Agent 任务未返回 run_id");
  return getAgentRun(token, runId, signal);
}
