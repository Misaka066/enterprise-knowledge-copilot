import type {
  EvalQuestion,
  FeedbackCase,
  FeedbackCaseTransition,
  FeedbackCaseUpdate,
  MessageTrace,
} from "../types";
import { apiGet, apiPatch, apiPost, createIdempotencyKey, requestJson } from "../transport";

export type FeedbackCaseFilters = {
  status?: string;
  category?: string;
  assignee_id?: string;
  limit?: number;
  offset?: number;
};

export function listFeedbackCases(
  token: string,
  workspaceId: string,
  filters: FeedbackCaseFilters = {},
  signal?: AbortSignal,
): Promise<FeedbackCase[]> {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    if (value !== undefined && value !== "") params.set(key, String(value));
  }
  const query = params.toString();
  return apiGet<FeedbackCase[]>(
    `/workspaces/${workspaceId}/feedback-cases${query ? `?${query}` : ""}`,
    token,
    signal,
  );
}

export function updateFeedbackCase(
  token: string,
  caseId: string,
  payload: FeedbackCaseUpdate,
): Promise<FeedbackCase> {
  return apiPatch<FeedbackCase>(`/feedback-cases/${caseId}`, payload, token);
}

// Every transition carries its own idempotency key so a retried request
// cannot move the case twice.
export function transitionFeedbackCase(
  token: string,
  caseId: string,
  payload: FeedbackCaseTransition,
  idempotencyKey: string = createIdempotencyKey(),
): Promise<FeedbackCase> {
  return requestJson<FeedbackCase>("POST", `/feedback-cases/${caseId}/transition`, payload, {
    token,
    idempotencyKey,
  });
}

export function runFeedbackCaseRegression(
  token: string,
  caseId: string,
  mode: "answer" | "retrieval" = "answer",
): Promise<FeedbackCase> {
  return apiPost<FeedbackCase>(`/feedback-cases/${caseId}/regression`, { mode }, token);
}

export function createFeedbackCaseEvalQuestion(
  token: string,
  caseId: string,
  knowledgeBaseId?: string,
): Promise<EvalQuestion> {
  return apiPost<EvalQuestion>(
    `/feedback-cases/${caseId}/eval-question`,
    knowledgeBaseId ? { knowledge_base_id: knowledgeBaseId } : {},
    token,
  );
}

/** G-11: the reported answer's trace, readable by case handlers. */
export function getFeedbackCaseTrace(token: string, caseId: string, signal?: AbortSignal): Promise<MessageTrace> {
  return apiGet<MessageTrace>(`/feedback-cases/${caseId}/trace`, token, signal);
}
