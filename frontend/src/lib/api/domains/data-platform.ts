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

export type SupplyPackage = {
  dataset_id: string;
  dataset_name: string;
  version_id: string;
  version_no: number;
  dataset_role: 'core' | 'online' | 'development' | string;
  kind: string;
  dataset_hash: string;
  contract_version: string;
  requires_snapshot: boolean;
  snapshot_id: string | null;
  snapshot_status: string | null;
  case_count: number;
  rag_count: number;
  agent_count: number;
  development_conflict_count: number;
  task_count: number;
  completed_task_count: number;
  open_issue_count: number;
  created_at: string;
};

export type OnlineDraftPreflight = {
  dataset_id: string;
  dataset_name: string;
  total_draft_cases: number;
  valid_cases: number;
  revoked_or_invalid_cases: number;
  rag_cases: number;
  agent_cases: number;
  development_conflict_count: number;
  development_conflict_case_ids: string[];
  core_overlap_count: number;
  acceptance_ready: boolean;
  blocking_reasons: string[];
};

export type DataSupplySummary = {
  knowledge_base_id: string;
  knowledge_base_name: string;
  retrieval_supply: {
    served_documents: number;
    business_date: string;
    embedding_identity: {
      embedding_provider?: string | null;
      embedding_model?: string | null;
      embedding_dim?: number | null;
    };
    snapshots: {
      total: number;
      available: number;
      unavailable: number;
      latest: {
        id: string;
        name: string;
        business_date: string;
        content_hash: string;
        version_count: number;
        status: string;
        unavailable_reason?: string | null;
        created_at: string;
      } | null;
    };
  };
  evaluation_supply: {
    sampling: {
      enabled: boolean;
      target_size: number;
      dataset_id: string | null;
      last_collected_at: string | null;
      next_refresh_at: string | null;
      rotation_status: string;
      rotation_required: number;
      rotation_available: number;
      rotation_clean_available: number;
      shortage: number;
      blocked_error?: string | null;
    };
    sample_pool: {
      visible_pending: number;
      visible_annotated: number;
      revoked_or_unavailable: number;
      pending_by_kind: { rag: number; agent: number };
      annotated_by_kind: { rag: number; agent: number };
      annotated_by_source: { message: number; feedback: number };
      unused_annotated: number;
      unused_acceptance_eligible: number;
    };
    online_draft_preflight: OnlineDraftPreflight | null;
    published_packages: SupplyPackage[];
  };
};

export type RepairDraftResult = {
  knowledge_base_id: string;
  dataset_id: string;
  retained_cases: number;
  evicted_cases: number;
  rotation_status: string;
};

export const getDataSupply = (token: string, kbId: string, signal?: AbortSignal) =>
  apiGet<DataSupplySummary>(`/data/supply?knowledge_base_id=${encodeURIComponent(kbId)}`, token, signal);

export const repairSupplyDraft = (token: string, kbId: string) =>
  apiPost<RepairDraftResult>(`/data/supply/${encodeURIComponent(kbId)}/repair-draft`, {}, token);

export const collectOnlineSamples = (token: string, kbId: string) =>
  apiPost<Record<string, unknown>>(`/eval/workbench/sampling/${encodeURIComponent(kbId)}/collect`, {}, token);
