import type { Candidate, EvalQuestion, EvalRun, EvidenceAnchor, ExperienceMetrics } from "../types";
import { apiDelete, apiGet, apiPatch, apiPost } from "../transport";

export async function listEvalQuestions(
  token: string,
  kbId: string,
  signal?: AbortSignal,
): Promise<EvalQuestion[]> {
  return apiGet<EvalQuestion[]>(`/knowledge-bases/${kbId}/eval/questions`, token, signal);
}

export async function createEvalQuestion(
  token: string,
  kbId: string,
  payload: {
    question: string;
    evidence_anchors?: EvidenceAnchor[] | null;
    expected_doc_id?: string | null;
    expected_chunk_ids?: string[] | null;
    expected_answer?: string | null;
  },
  signal?: AbortSignal,
): Promise<EvalQuestion> {
  return apiPost<EvalQuestion>(
    `/knowledge-bases/${kbId}/eval/questions`,
    payload,
    token,
    signal,
  );
}

/** W-05: complete a question's gold anchors and expected answer. */
export async function updateEvalQuestion(
  token: string,
  questionId: string,
  payload: {
    question?: string;
    evidence_anchors?: EvidenceAnchor[] | null;
    expected_doc_id?: string | null;
    expected_answer?: string | null;
  },
): Promise<EvalQuestion> {
  return apiPatch<EvalQuestion>(`/eval/questions/${questionId}`, payload, token);
}

export async function deleteEvalQuestion(
  token: string,
  questionId: string,
  signal?: AbortSignal,
): Promise<void> {
  return apiDelete(`/eval/questions/${questionId}`, token, signal);
}

export async function runEval(
  token: string,
  kbId: string,
  payload: {
    top_k?: number | null;
    run_generation?: boolean;
    suite_name?: string | null;
    dataset_version?: string | null;
    /** I-07: judge document applicability on this day (YYYY-MM-DD) instead of today. */
    business_date?: string | null;
    /** W-05: owner-only pre-publish run; each pending version replaces its document's current one. */
    preview_version_ids?: string[] | null;
  },
  signal?: AbortSignal,
): Promise<EvalRun> {
  return apiPost<EvalRun>(`/knowledge-bases/${kbId}/eval/run`, payload, token, signal);
}

export async function listEvalRuns(
  token: string,
  kbId: string,
  signal?: AbortSignal,
): Promise<EvalRun[]> {
  return apiGet<EvalRun[]>(`/knowledge-bases/${kbId}/eval/runs`, token, signal);
}

export async function getExperienceMetrics(
  token: string,
  workspaceId: string,
  signal?: AbortSignal,
): Promise<ExperienceMetrics> {
  return apiGet<ExperienceMetrics>(
    `/workspaces/${workspaceId}/experience-metrics`,
    token,
    signal,
  );
}

export async function debugRetrieval(
  token: string,
  kbId: string,
  payload: { query: string; top_k?: number },
  signal?: AbortSignal,
): Promise<Candidate[]> {
  return apiPost<Candidate[]>(
    `/knowledge-bases/${kbId}/retrieval/debug`,
    payload,
    token,
    signal,
  );
}
