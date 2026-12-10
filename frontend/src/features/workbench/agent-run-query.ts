import { queryOptions } from "@tanstack/react-query";
import { getAgentRun } from "@/lib/api/domains/agent-runs";

export const agentRunKey = (userId: string, runId: string) => ["agent-run", userId, runId] as const;

// Timeline and inspector observe the same item, including while the detail
// panel is closed. Poll only unfinished runs; a failed read is not a terminal run.
export function agentRunOptions(token: string, userId: string, runId: string) {
  return queryOptions({
    queryKey: agentRunKey(userId, runId),
    queryFn: ({ signal }) => getAgentRun(token, runId, signal),
    enabled: Boolean(token && userId && runId),
    retry: false,
    staleTime: 0,
    refetchInterval: (query) => query.state.status === "error" || !query.state.data || ["planning", "running", "awaiting_approval", "pending"].includes(query.state.data.status) ? 2500 : false,
  });
}
