import { apiGet, apiPost } from '../transport';

export type KnowledgeSnapshot = {
  id: string;
  name: string;
  knowledge_base_id: string;
  business_date: string;
  manifest: { versions?: { version_id: string }[] };
  content_hash: string;
  status: string;
  unavailable_reason?: string | null;
  created_at: string;
};

export type AssetFacet = "all" | "feedback" | "eval" | "candidate" | "publication" | "non_applicable";

export type DataAsset = {
  pending_versions?: number[];
  candidate_version_no?: number | null;
  candidate_status?: { quality: string; publish: string; index: string } | null;
  id: string;
  filename: string;
  knowledge_base_id: string;
  kb_name: string;
  status: string;
  version_no: number | null;
  quality_status: string | null;
  publish_status: string | null;
  quality_score: number | null;
  applicability?: {
    status: string;
    effective_from?: string | null;
    effective_until?: string | null;
  } | null;
  governance_reasons: string[];
  feedback_count: number;
  eval_case_count: number;
};

export type DataJob = {
  id: string;
  kb_id: string;
  kb_name: string;
  filename: string;
  status: string;
  progress: number;
  error: string | null;
  retryable: boolean;
  retry_of_id?: string | null;
  failure_kind?: string | null;
  manual_retry_allowed?: boolean;
  document_id: string | null;
};

export type DataOverview = {
  assets: {
    total: number;
    indexed: number;
    failed: number;
    processing: number;
    governance_todo: number;
    with_feedback: number;
    with_eval: number;
    candidate_pending: number;
  };
  quality: {
    passed: number;
    degraded: number;
    failed: number;
    unassessed: number;
  };
  applicability: {
    effective: number;
    expired: number;
    not_yet_effective: number;
    superseded: number;
    conflicts: number;
  };
  jobs_24h: {
    total: number;
    running: number;
    pending: number;
    completed: number;
    failed: number;
    cancelled: number;
    success_rate: number | null;
  };
  snapshots: {
    total: number;
    available: number;
    unavailable: number;
  } | null;
};

export const getDataOverview = (token: string, query: string, signal?: AbortSignal) =>
  apiGet<DataOverview>(`/data/overview?${query}`, token, signal);

export const listAssets = (token: string, query: string, signal?: AbortSignal) =>
  apiGet<DataAsset[]>(`/data/assets?${query}`, token, signal);

export const listDataJobs = (token: string, query: string, signal?: AbortSignal) =>
  apiGet<DataJob[]>(`/data/jobs?${query}`, token, signal);

export const listSnapshots = (token: string, kbId: string, signal?: AbortSignal) =>
  apiGet<KnowledgeSnapshot[]>(`/data/snapshots?knowledge_base_id=${encodeURIComponent(kbId)}`, token, signal);

export const createSnapshot = (
  token: string,
  knowledge_base_id: string,
  name: string,
  business_date?: string,
) =>
  apiPost<KnowledgeSnapshot>(
    '/data/snapshots',
    {
      knowledge_base_id,
      name,
      ...(business_date ? { business_date } : {}),
    },
    token,
  );
