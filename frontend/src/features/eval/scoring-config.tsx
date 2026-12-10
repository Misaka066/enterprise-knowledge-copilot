"use client";

import type { EvaluationConfig } from '@/lib/api/domains/evaluation-platform';
import { Input, Select } from '@/components/ui/input';
import { Alert } from '@/components/ui/alert';

const dimensions = ['process', 'result', 'expression'] as const;
const groups = ['rag', 'agent'] as const;
const dimensionNames = { process: '过程', result: '结果', expression: '表达' };
export const datasetRoles = { core: '核心集合', online: '现网回流', development: '开发调优' };
const defaults: EvaluationConfig = { contract_version: 'evaluation-quality/v1', dataset_role: 'core', case_pass_score: 80, weights: { rag: { process: 20, result: 60, expression: 20 }, agent: { process: 40, result: 50, expression: 10 } } };
export type ScoringDraft = { dataset_role: EvaluationConfig['dataset_role']; case_pass_score: string; weights: Record<'rag' | 'agent', Record<typeof dimensions[number], string>> };
export function scoringDraft(config?: Partial<EvaluationConfig>): ScoringDraft {
  return { dataset_role: config?.dataset_role ?? defaults.dataset_role, case_pass_score: String(config?.case_pass_score ?? defaults.case_pass_score),
    weights: Object.fromEntries(groups.map(group => [group, Object.fromEntries(dimensions.map(dimension => [dimension, String(config?.weights?.[group]?.[dimension] ?? defaults.weights[group][dimension])]))])) as ScoringDraft['weights'] };
}
export function parseScoringConfig(draft: ScoringDraft): EvaluationConfig {
  const score = Number(draft.case_pass_score);
  if (!draft.case_pass_score.trim() || !Number.isFinite(score) || score < 0 || score > 100) throw new Error('单题通过分数必须在 0–100 之间。');
  if (!(draft.dataset_role in datasetRoles)) throw new Error('请选择有效的集合用途。');
  const weights = {} as EvaluationConfig['weights'];
  for (const group of groups) {
    const values = dimensions.map(key => Number(draft.weights[group][key]));
    if (dimensions.some(key => !draft.weights[group][key].trim()) || values.some(value => !Number.isFinite(value) || value <= 0) || Math.abs(values.reduce((sum, value) => sum + value, 0) - 100) > 1e-7) {
      throw new Error(`${group === 'rag' ? 'RAG' : 'Agent'} 各维度权重必须大于 0，且合计为 100。`);
    }
    weights[group] = Object.fromEntries(dimensions.map((key, index) => [key, values[index]])) as EvaluationConfig['weights']['rag'];
  }
  return { contract_version: 'evaluation-quality/v1', dataset_role: draft.dataset_role, case_pass_score: score, weights };
}
export function scoringError(draft: ScoringDraft): string {
  try { parseScoringConfig(draft); return ''; } catch (error) { return error instanceof Error ? error.message : String(error); }
}
export function ScoringConfigEditor({ value, onChange }: { value: ScoringDraft; onChange: (value: ScoringDraft) => void }) {
  const error = scoringError(value);
  return <fieldset className="min-w-0 space-y-3 border-t border-slate-100 pt-3"><legend className="text-sm font-medium">评分配置</legend>
    <div className="grid gap-3 sm:grid-cols-2"><Select label="集合用途" value={value.dataset_role} onChange={e => onChange({ ...value, dataset_role: e.target.value as ScoringDraft['dataset_role'] })}>{Object.entries(datasetRoles).map(([key, name]) => <option key={key} value={key}>{name}</option>)}</Select><Input label="单题通过分数" type="number" min="0" max="100" step="any" value={value.case_pass_score} onChange={e => onChange({ ...value, case_pass_score: e.target.value })}/></div>
    <details><summary className="cursor-pointer text-sm text-brand-700">维度权重</summary><div className="mt-3 space-y-4">{groups.map(group => <fieldset key={group} className="min-w-0"><legend className="mb-2 text-sm font-medium">{group === 'rag' ? 'RAG' : 'Agent'} 权重（合计 100）</legend><div className="grid gap-3 sm:grid-cols-3">{dimensions.map(key => <Input key={key} label={`${group === 'rag' ? 'RAG' : 'Agent'} ${dimensionNames[key]}权重`} type="number" min="0.0001" max="100" step="any" value={value.weights[group][key]} onChange={e => onChange({ ...value, weights: { ...value.weights, [group]: { ...value.weights[group], [key]: e.target.value } } })}/>)}</div></fieldset>)}</div></details>
    {error && <Alert variant="error">{error}</Alert>}
    <p className="text-xs text-slate-500">评分配置随发布版本冻结。单题还需核心结果达标且无风险违规。</p>
  </fieldset>;
}
export function ScoringConfigSummary({ config }: { config?: Partial<EvaluationConfig> }) {
  if (!config || !Object.keys(config).length) return <p className="text-xs text-slate-500">此版本未返回评分配置。</p>;
  return <div className="space-y-1 text-xs text-slate-600"><p>集合用途：{config.dataset_role ? datasetRoles[config.dataset_role] : '未知'} · 单题通过分数：{config.case_pass_score ?? '未知'}</p>{groups.map(group => <p key={group}>{group === 'rag' ? 'RAG' : 'Agent'}：{dimensions.map(key => `${dimensionNames[key]} ${config.weights?.[group]?.[key] ?? '未知'}`).join(' / ')}</p>)}</div>;
}
