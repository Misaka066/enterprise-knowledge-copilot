import { apiDelete, apiGet, apiPost, apiPut, createIdempotencyKey, requestJson, requestStream } from '../transport';
export type DatasetKind = 'rag' | 'agent_contract' | 'agent' | 'mixed';
export type EvaluationConfig = { contract_version: 'evaluation-quality/v1'; dataset_role: 'core' | 'online' | 'development'; case_pass_score: number; weights: Record<'rag' | 'agent', Record<'process' | 'result' | 'expression', number>> };
export type Dataset = {id:string;name:string;kind:DatasetKind;knowledge_base_id:string;draft_cases:Record<string,unknown>[];evaluation_config?:Partial<EvaluationConfig>};
export type DatasetVersion={id:string;dataset_id:string;version_no:number;cases:Record<string,unknown>[];snapshot_id:string|null;dataset_hash:string;kind:string;evaluation_config?:Partial<EvaluationConfig>};
export type BudgetDomain = { id:string; name:string; cap_usd:number; acceptance_reserve_usd:number; spent_usd:number; reserved_usd:number; development_remaining_usd?:number; remaining_usd?:number };
export type TaskInput = {dataset_version_id:string;snapshot_id:string|null;max_cost_usd:number;run_generation:boolean;baseline_run_id?:string|null;budget_domain_id?:string|null;purpose?:'development'|'acceptance';case_ids?:string[]|null};
export type EvaluationTask={config?:Record<string,unknown>;snapshot_id?:string|null;dataset_version_id?:string;budget_domain_id?:string|null;experiment_id?:string|null;id:string;kind:string;status:string;error:string|null;results:Record<string,unknown>[];summary:Record<string,unknown>;max_cost_usd:number;spent_cost_usd:number;reserved_cost_usd:number;created_at:string;eval_run_id:string|null};
export type RegressionPolicy={dataset_name?:string;dataset_kind?:string;dataset_version_no?:number;snapshot_name?:string|null;owner_email?:string;id:string;knowledge_base_id:string;version_id:string;snapshot_id:string|null;baseline_run_id:string|null;enabled:boolean;triggers:string[];max_cost_usd:number;run_generation:boolean};
export const getDatasets=(t:string,k:string,s?:AbortSignal)=>apiGet<Dataset[]>(`/eval/datasets?knowledge_base_id=${k}`,t,s);
export const saveDataset=(t:string,p:Omit<Dataset,'id'> & {copy_live?:boolean},id?:string)=>id?apiPut<Dataset>(`/eval/datasets/${id}`,p,t):apiPost<Dataset>('/eval/datasets',p,t);
export const getVersions=(t:string,id:string,s?:AbortSignal)=>apiGet<DatasetVersion[]>(`/eval/datasets/${id}/versions`,t,s);
export const publishDataset=(t:string,id:string,snapshot_id:string|null)=>apiPost<DatasetVersion>(`/eval/datasets/${id}/publish`,{snapshot_id},t);
export const getTasks=(t:string,k:string,s?:AbortSignal)=>apiGet<EvaluationTask[]>(`/eval/tasks?knowledge_base_id=${k}`,t,s);
export const submitTask=(t:string,p:TaskInput)=>requestJson<EvaluationTask>('POST','/eval/tasks',p,{token:t,idempotencyKey:createIdempotencyKey()});
export const getBudgetDomains=(t:string,k:string,s?:AbortSignal)=>apiGet<BudgetDomain[]>(`/eval/workbench/budgets?knowledge_base_id=${encodeURIComponent(k)}`,t,s);
export const cancelTask=(t:string,id:string)=>apiPost<EvaluationTask>(`/eval/tasks/${id}/cancel`,{},t);
export const getReport=(t:string,id:string)=>apiGet<Record<string,unknown>>(`/eval/tasks/${id}/report`,t);
export const getMarkdownReport=async(t:string,id:string)=>{
 const res=await requestStream(`/eval/tasks/${encodeURIComponent(id)}/report?format=markdown`,{method:'GET',token:t});
 return res.text();
};
export const getPolicies=(t:string,k:string,s?:AbortSignal)=>apiGet<RegressionPolicy[]>(`/eval/policies?knowledge_base_id=${k}`,t,s);
export const savePolicy=(t:string,p:Omit<RegressionPolicy,'id'>,id?:string)=>{
 const {knowledge_base_id,version_id,snapshot_id,baseline_run_id,enabled,triggers,max_cost_usd,run_generation}=p;
 const body={knowledge_base_id,version_id,snapshot_id,baseline_run_id,enabled,triggers,max_cost_usd,run_generation};
 return id?apiPut<RegressionPolicy>(`/eval/policies/${id}`,body,t):apiPost<RegressionPolicy>('/eval/policies',body,t);
};
export const deletePolicy=(t:string,id:string)=>apiDelete(`/eval/policies/${encodeURIComponent(id)}`,t);

export type SamplingPolicy={
 id?:string;
 knowledge_base_id:string;
 enabled:boolean;
 target_size:number;
 dataset_id:string|null;
 last_collected_at:string|null;
 next_refresh_at:string|null;
 last_result:Record<string,unknown>;
};
export const getSamplingPolicy=(t:string,k:string,s?:AbortSignal)=>apiGet<SamplingPolicy>(`/eval/workbench/sampling?knowledge_base_id=${encodeURIComponent(k)}`,t,s);

export type EvaluationEvent={id:string;event_type:string;identity:string;created_at:string;processed_at:string|null;status:'pending'|'dispatched'|'failed';dispatch_errors:Record<string,string>};
export const getEvents=(t:string,k:string,s?:AbortSignal)=>apiGet<EvaluationEvent[]>(`/eval/events?knowledge_base_id=${k}`,t,s);

export const reviewTask=(t:string,id:string)=>apiPost<EvaluationTask>(`/eval/tasks/${id}/review`,{},t);

export const importCIReport=(t:string,k:string,report:unknown)=>apiPost<EvaluationTask>('/eval/ci-reports',{knowledge_base_id:k,report},t);

export const exportDatasetVersion=(t:string,id:string,versionId:string)=>apiGet<Record<string,unknown>>(`/eval/datasets/${id}/versions/${versionId}/export`,t);
