import { apiGet, apiPost } from '../transport';
export type KnowledgeSnapshot = { id:string; name:string; knowledge_base_id:string; business_date:string; manifest: { versions?: {version_id:string}[] }; content_hash:string; status:string; created_at:string };
export type DataAsset = { candidate_version_no?:number|null;candidate_status?:{quality:string;publish:string;index:string}|null; id:string; filename:string; knowledge_base_id:string; kb_name:string; status:string; version_no:number|null; quality_status:string|null; publish_status:string|null; quality_score:number|null; applicability:{status:string}; governance_reasons:string[]; feedback_count:number; eval_case_count:number };
export type DataJob = { id:string; kb_id:string; kb_name:string; filename:string; status:string; progress:number; error:string|null; retryable:boolean; document_id:string|null };
export const listAssets = (token:string, query:string, signal?:AbortSignal) => apiGet<DataAsset[]>(`/data/assets?${query}`,token,signal);
export const listDataJobs = (token:string, query:string, signal?:AbortSignal) => apiGet<DataJob[]>(`/data/jobs?${query}`,token,signal);
export const listSnapshots = (token:string,kbId:string,signal?:AbortSignal) => apiGet<KnowledgeSnapshot[]>(`/data/snapshots?knowledge_base_id=${encodeURIComponent(kbId)}`,token,signal);
export const createSnapshot = (token:string, knowledge_base_id:string,name:string) => apiPost<KnowledgeSnapshot>('/data/snapshots',{knowledge_base_id,name},token);
