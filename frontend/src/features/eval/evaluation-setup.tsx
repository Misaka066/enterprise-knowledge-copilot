"use client";

import { useEffect, useState } from 'react';
import { Alert } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Input, Select } from '@/components/ui/input';
import { Checkbox } from '@/components/ui/toggle';
import type { KnowledgeSnapshot } from '@/lib/api/domains/data-platform';
import { getBudgetDomains, getVersions, type BudgetDomain, type Dataset, type DatasetVersion, type EvaluationTask, type TaskInput } from '@/lib/api/domains/evaluation-platform';
import { datasetRequiresSnapshot } from './dataset-contract';
import { ScoringConfigSummary } from './scoring-config';
import { formatTaskLabel } from './task-results';

export type Setup = TaskInput & { baseline_run_id: string | null };
export function EvaluationSetup({ token, kbId, datasets, snapshots, tasks, mode, busy, onSubmit, active = true, initialSnapshotId = '' }: {
  token: string; kbId: string; datasets: Dataset[]; snapshots: KnowledgeSnapshot[]; tasks: EvaluationTask[];
  mode: 'run' | 'policy'; busy: boolean; onSubmit: (setup: Setup) => Promise<void>; active?: boolean; initialSnapshotId?: string;
}) {
  const [dataset, setDataset] = useState(''), [versions, setVersions] = useState<DatasetVersion[]>([]), [version, setVersion] = useState('');
  const [snapshot, setSnapshot] = useState(initialSnapshotId), [budget, setBudget] = useState(''), [baseline, setBaseline] = useState(''), [generation, setGeneration] = useState(false);
  const [loading, setLoading] = useState(false), [error, setError] = useState('');
  const [domains, setDomains] = useState<BudgetDomain[]>([]), [domain, setDomain] = useState(''), [domainError, setDomainError] = useState(''), [domainsLoading, setDomainsLoading] = useState(false), [reloadDomains, setReloadDomains] = useState(0);
  const [purpose, setPurpose] = useState<'development' | 'acceptance'>('development'), [scope, setScope] = useState('all'), [caseIds, setCaseIds] = useState<string[]>([]);
  const kind = datasets.find(row => row.id === dataset)?.kind;
  const isAgent = kind === 'agent' || kind === 'agent_contract';
  const selectedVersion = versions.find(row => row.id === version);
  const requiresSnapshot = selectedVersion
    ? datasetRequiresSnapshot(selectedVersion.kind, selectedVersion.cases)
    : !isAgent;
  const selectableCases = selectedVersion?.cases.filter(row => typeof row.case_id === 'string' && row.case_id.trim()) ?? [];
  useEffect(() => {
    if (mode !== 'run' || !active || !kbId) return;
    const controller = new AbortController(); setDomainsLoading(true); setDomainError('');
    getBudgetDomains(token, kbId, controller.signal).then(rows => { if (!controller.signal.aborted) setDomains(rows); })
      .catch(error => { if (!controller.signal.aborted) { setDomains([]); setDomainError(error instanceof Error ? error.message : String(error)); } })
      .finally(() => { if (!controller.signal.aborted) setDomainsLoading(false); });
    return () => controller.abort();
  }, [token, kbId, mode, active, reloadDomains]);
  useEffect(() => {
    setVersions([]); setLoading(false); setVersion(''); setBaseline(''); setCaseIds([]); setScope('all'); setError('');
    if (initialSnapshotId) setSnapshot(prev => prev || initialSnapshotId);
    if (!dataset) return;
    const controller = new AbortController(); setLoading(true);
    getVersions(token, dataset, controller.signal).then(rows => { if (!controller.signal.aborted) setVersions(rows); })
      .catch(e => { if (!controller.signal.aborted) setError(e instanceof Error ? e.message : String(e)); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [dataset, token, initialSnapshotId]);
  const budgetValid = budget.trim() !== '' && Number.isFinite(Number(budget)) && Number(budget) > 0 && Number(budget) <= 100;
  const hasSnapshot = !requiresSnapshot || Boolean(snapshot || selectedVersion?.snapshot_id);
  const missingReasons: string[] = [];
  if (!dataset) missingReasons.push('选择数据集');
  else if (!selectedVersion) missingReasons.push('选择已发布版本');
  if (!budgetValid) missingReasons.push('填写单次预算（0.0001–100 USD）');
  if (selectedVersion && !hasSnapshot) missingReasons.push('选择知识快照');
  if (mode === 'run' && scope === 'selected' && caseIds.length === 0) missingReasons.push('勾选至少 1 道运行题目');
  const selectedBudget = domains.find(row => row.id === domain);
  const scenario = kind === 'mixed' || selectedVersion?.cases.some(c =>
    (scope === 'all' || caseIds.includes(String(c.case_id))) && Array.isArray(c.turns) && c.turns.length);
  if (purpose === 'acceptance') {
    if (!selectedBudget) missingReasons.push('选择累计预算');
    if (kind === 'agent_contract' || !['core', 'online'].includes(selectedVersion?.evaluation_config?.dataset_role ?? '')) missingReasons.push('选择核心或回流题集');
  }
  if (!isAgent && !generation && (purpose === 'acceptance' || scenario)) missingReasons.push('开启生成与 Judge 评分');
  const valid = !missingReasons.length && !!selectedVersion && !loading && budgetValid
    && hasSnapshot
    && (mode !== 'run' || ((!domain || (!domainsLoading && domains.some(row => row.id === domain))) && (scope === 'all' || (purpose === 'development' && caseIds.length > 0 && caseIds.every(id => selectableCases.some(row => row.case_id === id))))));
  return <Card><CardHeader><CardTitle>{mode === 'run' ? '发起后台评测' : '新建自动回归规则'}</CardTitle><p className="text-sm text-slate-600">{mode === 'run' ? '使用冻结题集运行；关闭页面后可回来查看进度和报告。' : '固定评测输入、对照与预算，保存后再启用。'}</p></CardHeader><CardContent className="space-y-4">
    {error && <Alert variant="error">{error}</Alert>}
    <fieldset disabled={busy} className="min-w-0 space-y-4">
    <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
      <Select label="数据集" value={dataset} onChange={e => { setDataset(e.target.value); setVersion(''); if (!initialSnapshotId) setSnapshot(''); setCaseIds([]); setScope('all'); }}><option value="">选择已保存数据集</option>{datasets.map(d => <option key={d.id} value={d.id}>{d.name} · {d.kind === 'mixed' ? 'RAG + Agent' : d.kind === 'rag' ? '知识问答' : d.kind === 'agent' ? 'Agent 业务场景' : 'Agent 内置合同'}</option>)}</Select>
      <Select label="冻结版本" value={version} disabled={loading || !dataset} onChange={e => { setVersion(e.target.value); if (!initialSnapshotId) setSnapshot(''); setCaseIds([]); setScope('all'); }}><option value="">{loading ? '正在加载版本…' : dataset && !versions.length ? '尚无发布版本，请先发布' : '选择已发布版本'}</option>{versions.map(v => <option key={v.id} value={v.id}>版本 {v.version_no} · {v.kind === 'agent_contract' ? '内置合同套件' : `${v.cases.length} 题`}</option>)}</Select>
      <Input label="单次预算（USD）" type="number" min="0.0001" max="100" step="0.01" value={budget} onChange={e => setBudget(e.target.value)} helperText="调用前校验已结算费用与未决预留。"/>
      {requiresSnapshot && <Select label="知识快照覆盖（可选）" value={snapshot} onChange={e => setSnapshot(e.target.value)}><option value="">使用版本默认快照</option>{snapshots.map(s => <option key={s.id} value={s.id}>{s.name} · {s.business_date}</option>)}</Select>}
      <Select label="对照运行（可选）" value={baseline} onChange={e => setBaseline(e.target.value)}><option value="">无相对对照</option>{tasks.filter(t => t.eval_run_id).map(t => <option key={t.id} value={t.eval_run_id!}>{formatTaskLabel(t)}</option>)}</Select>
      {!isAgent && <label className="flex min-h-11 items-center gap-2 text-sm text-slate-700"><Checkbox checked={generation} onChange={e => setGeneration(e.target.checked)}/>生成与 Judge 评分</label>}
      {mode === 'run' && <><div className="space-y-1"><Select label="累计预算归属" value={domain} disabled={domainsLoading} onChange={e => setDomain(e.target.value)}><option value="">仅使用单次预算</option>{domains.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}</Select><Button variant="ghost" size="sm" disabled={domainsLoading} onClick={() => setReloadDomains(value => value + 1)}>刷新累计预算</Button></div><Select label="任务用途" value={purpose} onChange={e => { setPurpose(e.target.value as typeof purpose); setScope('all'); setCaseIds([]); }}><option value="development">开发调优</option><option value="acceptance">最终验收</option></Select></>}
    </div>
    {selectedBudget && <p className="text-xs text-slate-600">累计预算（USD） · 已消费 {selectedBudget.spent_usd} · 预留中 {selectedBudget.reserved_usd} · 开发可用 {selectedBudget.development_remaining_usd ?? '—'} · 验收预留额度 {selectedBudget.acceptance_reserve_usd}</p>}
    {!isAgent && !generation && <p className="text-xs text-slate-600">{scenario || purpose === 'acceptance' ? '该任务需要生成与评分，开启后可能产生模型费用。' : '仅运行检索，向量和精排服务可能计费。'}</p>}
    {mode === 'run' && domainError && <Alert variant="error">累计预算加载失败：{domainError}</Alert>}
    {selectedVersion && <ScoringConfigSummary config={selectedVersion.evaluation_config}/>}
    {mode === 'run' && <div className="space-y-3"><Select label="运行题目范围" value={scope} disabled={!selectedVersion || purpose === 'acceptance'} onChange={e => { setScope(e.target.value); setCaseIds([]); }}><option value="all">完整题集</option><option value="selected">选择部分题目</option></Select>
      {purpose === 'acceptance' && <p className="text-xs text-slate-500">最终验收必须运行完整题集。</p>}
      {scope === 'selected' && <fieldset className="max-h-64 min-w-0 space-y-2 overflow-y-auto rounded-lg border p-3"><legend className="px-1 text-xs">选择本次运行的题目</legend>{selectableCases.length ? selectableCases.map(row => <label key={String(row.case_id)} className="flex min-h-10 items-start gap-2 text-sm"><Checkbox className="mt-1" checked={caseIds.includes(String(row.case_id))} onChange={e => setCaseIds(ids => e.target.checked ? [...ids, String(row.case_id)] : ids.filter(id => id !== row.case_id))}/><span className="min-w-0 [overflow-wrap:anywhere]">{String(row.question ?? row.case_id)} · {String(row.case_id)}</span></label>) : <p className="text-xs text-slate-500">此版本未提供可选择的 case_id，请运行完整题集。</p>}</fieldset>}
    </div>}
    {isAgent ? <Alert>{kind === 'agent' ? '执行已标注的 Agent 业务场景，核对工具参数、审批与业务终态。' : '执行仓库内置工具选择、审批安全与权限合同。'}工单操作使用独立沙箱。</Alert> : <p className="text-xs leading-relaxed text-slate-500">执行完成与质量通过分别判定。历史对照用于分析，正式基线仍需独立审核和提升。</p>}
    <div className="flex flex-wrap items-center gap-3">
      <Button disabled={!valid} onClick={() => void onSubmit({ dataset_version_id: version, snapshot_id: !requiresSnapshot ? null : snapshot || selectedVersion?.snapshot_id || null, max_cost_usd: Number(budget), run_generation: isAgent || generation, baseline_run_id: baseline || null, ...(mode === 'run' ? { budget_domain_id: domain || null, purpose, case_ids: scope === 'selected' ? caseIds : null } : {}) })}>{mode === 'run' ? '提交后台评测' : '保存关闭的回归规则'}</Button>
      {!valid && missingReasons.length > 0 ? <span className="text-xs text-slate-500">提交前还需：{missingReasons.join('、')}</span> : null}
    </div>
    </fieldset>
  </CardContent></Card>;
}
