"use client";

import { useCallback, useEffect, useRef, useState } from 'react';
import { apiGet, apiPost, requestJson } from '@/lib/api/transport';
import { getBudgetDomains, getDatasets, getTasks, getVersions, type BudgetDomain, type Dataset, type DatasetVersion, type EvaluationTask } from '@/lib/api/domains/evaluation-platform';
import { listSnapshots, type KnowledgeSnapshot } from '@/lib/api/domains/data-platform';
import { Alert } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Input, Select, Textarea } from '@/components/ui/input';
import { SectionTabs } from '@/components/ui/section-tabs';
import { Checkbox } from '@/components/ui/toggle';
import { datasetRequiresSnapshot } from './dataset-contract';
import { formatTaskLabel } from './task-results';

type ObjectValue = Record<string, unknown>;
type Scope = { token: string; kbId: string };
type Budget = BudgetDomain;
type PromptModule = 'generation' | 'verification' | 'planning';
type Module = PromptModule | 'retrieval' | 'rerank' | 'memory';
type Prompt = { id: string; name: string; module: PromptModule; content: string; content_hash?: string };
type Experiment = { id: string; name: string; status: string; definition?: ObjectValue };
type Sample = { id: string; source_kind?: string; status?: string; snapshot?: ObjectValue; annotation?: ObjectValue };
type SamplingPolicy = { knowledge_base_id: string; enabled: boolean; dataset_id: string | null; target_size: number; last_collected_at?: string | null };
type Issue = { id: string; case_id: string; category: string; status: string; fix?: ObjectValue; regression_task_id?: string | null; note?: string };
type Reviews = { selection: { random_case_ids: string[]; focused_case_ids: string[] }; reviews: ObjectValue[]; agreement: unknown };
type Remote<T> = { data: T; loading: boolean; error: string; refresh: () => void };
const prefix = '/eval/workbench';
const modules: Record<Module, string> = { retrieval: '检索', rerank: '重排', generation: '生成', verification: '核验', planning: 'Agent 规划', memory: 'Memory 选择' };
const promptModules: PromptModule[] = ['generation', 'verification', 'planning'];
const issueStatuses: Record<string, string> = { open: '待处理', in_progress: '处理中', fixed: '已修复待回归', resolved: '已解决', dismissed: '已排除' };
const labels: Record<string, string> = {
  status: '状态', passed: '通过', failed: '未通过', unknown: '未知', inconclusive: '证据不足', not_applicable: '不适用',
  missing_tasks: '数据不完整', incomplete: '未完整完成', cancelled: '已取消', draft: '草稿', queued: '排队中', running: '运行中', completed: '已完成', pending: '待标注', annotated: '已标注',
  question: '问题', answer: '回答', expected_answer: '参考答案', quality: '质量', machine_quality: '机器判定',
  dimensions: '维度', process: '过程', result: '结果', expression: '表达', core_pass: '核心结果通过', risk_pass: '风险检查通过',
  score: '分数', reason: '理由', reasons: '判定依据', comparison: '比较结果', comparable: '是否可比',
  planned: '计划题数', pass_rate: '通过率', groups: '分组', risk_cases: '风险题数', metrics: '指标',
  case_id: '题目', task_id: '任务', random: '随机抽检', focused: '重点复核', selection: '抽检分组',
  missing_groups: '缺失验收组', independent_online_cases: '独立回流样本数', online_counts: '回流样本分组', candidate_identity: '候选身份',
  'core:rag': '核心 RAG', 'core:agent': '核心 Agent', 'online:rag': '回流 RAG', 'online:agent': '回流 Agent',
  full_acceptance_task_required: '任务必须已完成、用于验收并执行完整链路', invalid_acceptance_group: '任务集合用途或执行类型不属于验收四组',
  implementation_identity_missing: '缺少实现版本身份', duplicate_acceptance_group: '同一验收组选择了多个任务', duplicate_acceptance_case: '验收题目重复',
  independent_online_source_required: '回流样本缺少独立来源或来源重复', human_review_incomplete: '随机抽检或重点复核尚未完成',
  acceptance_groups_missing: '核心与回流的 RAG、Agent 四组不完整', candidate_identity_mismatch: '候选身份不一致',
  core_online_leakage: '核心与回流题目存在重复', development_acceptance_leakage: '开发与验收题目存在重复或近似',
  online_sample_minimum_not_met: '回流样本未达到总计 100 条且 RAG、Agent 各 20 条',
  acceptance_requires_shared_budget_domain: '联合验收任务必须属于同一累计预算', acceptance_task_scope_mismatch: '所选验收任务不属于当前知识库或已不可用',
  agreement: '人机一致率', agreement_rate: '一致率', reviewed: '已复核', total: '总数', matched: '一致数',
  knowledge: '知识与数据', reasoning: '检索与推理', engineering: '工具与工程', evaluation: '评测与标注',
  experiment_requires_fixed_route: '最终验收实验要求单一固定路由，请先关闭备用切换或选择「开发调优」用途',
  experiment_model_unavailable: '所选实验模型不在连接可用模型目录中，请先刷新模型目录',
  experiment_price_not_approved: '所选实验模型缺少已批准的价格依据，请先在「模型与连接」批准价格',
  experiment_rerank_disabled: '当前平台未启用精排服务，请在参数中指定 rerank_connection_id',
  experiment_configuration_changed: '基础配置在创建后发生了变更，请重新创建实验',
  sampling_not_enabled: '请先勾选「启用采样」并保存采样策略后再立即采集',
  online_dataset_required: '采样目标必须是「现网回流」用途的数据集',
};
function display(value: unknown): string { return value == null ? '未知' : typeof value === 'boolean' ? (value ? '是' : '否') : String(value); }
function label(value: unknown): string {
  const text = String(value), parts = text.split(':');
  if (parts.length === 3 && labels[`${parts[0]}:${parts[1]}`] && labels[parts[2]]) return `${labels[`${parts[0]}:${parts[1]}`]}：${labels[parts[2]]}`;
  return labels[text] ?? display(value);
}
function errorText(error: unknown): string { return label(error instanceof Error ? error.message : String(error)); }
function parseObject(value: string, name: string): ObjectValue {
  let parsed: unknown;
  try { parsed = JSON.parse(value); } catch { throw new Error(`${name}不是有效 JSON。`); }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error(`${name}必须是 JSON 对象。`);
  return parsed as ObjectValue;
}
function validNumber(value: string, min: number, max = Infinity): boolean {
  return value.trim() !== '' && Number.isFinite(Number(value)) && Number(value) >= min && Number(value) <= max;
}

// Each load owns its response. Keep an open comparison mounted during polling, never across a scope change.
function useRemote<T>(load: (signal: AbortSignal) => Promise<T>, empty: T, retainOnRefresh = false): Remote<T> {
  const [revision, setRevision] = useState(0);
  const [result, setResult] = useState<{ load: typeof load; revision: number; data?: T; error: string } | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal).then(data => {
      if (!controller.signal.aborted) setResult({ load, revision, data, error: '' });
    }).catch(error => {
      if (!controller.signal.aborted) setResult({ load, revision, error: errorText(error) });
    });
    return () => controller.abort();
  }, [load, revision]);
  const current = result?.load === load && result.revision === revision ? result : null;
  return { data: current?.data ?? (retainOnRefresh && result?.load === load ? result.data : undefined) ?? empty, loading: !current, error: current?.error ?? '', refresh: () => setRevision(value => value + 1) };
}
function useAction() {
  const request = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false), [error, setError] = useState(''), [message, setMessage] = useState('');
  useEffect(() => () => { request.current?.abort(); }, []);
  async function run<T>(send: (signal: AbortSignal) => Promise<T>, success: string, apply?: (value: T) => void) {
    if (request.current) return;
    const controller = new AbortController(); request.current = controller;
    setBusy(true); setError(''); setMessage('');
    try {
      const value = await send(controller.signal);
      if (!controller.signal.aborted) { apply?.(value); setMessage(success); }
    } catch (error) { if (!controller.signal.aborted) setError(errorText(error)); }
    finally { if (!controller.signal.aborted) { request.current = null; setBusy(false); } }
  }
  return { busy, error, message, run };
}
function Feedback({ action }: { action: ReturnType<typeof useAction> }) {
  return <>{action.error && <Alert variant="error">{action.error}</Alert>}{action.message && <Alert variant="success">{action.message}</Alert>}{action.busy && <p role="status" className="text-sm text-slate-500">正在提交…</p>}</>;
}
function LoadState({ resource, name }: { resource: { loading: boolean; error: string; refresh: () => void }; name: string }) {
  return <>{resource.loading && <p role="status" className="text-sm text-slate-500">正在加载{name}…</p>}{resource.error && <Alert variant="error">{name}加载失败：{resource.error} <Button size="sm" variant="ghost" onClick={resource.refresh}>重试{name}</Button></Alert>}</>;
}
function DataView({ value }: { value: unknown }) {
  if (Array.isArray(value)) return value.length ? <ol className="space-y-2">{value.map((row, i) => <li key={i}><DataView value={row}/></li>)}</ol> : <span className="text-slate-500">无记录</span>;
  if (value && typeof value === 'object' && !Object.keys(value).length) return <span className="text-slate-500">暂无结果字段</span>;
  if (value && typeof value === 'object') return <dl className="space-y-2 text-sm">{Object.entries(value).map(([key, item]) => <div key={key} className="min-w-0"><dt className="text-xs text-slate-500">{labels[key] ?? key}</dt><dd className="whitespace-pre-wrap break-words"><DataView value={item}/></dd></div>)}</dl>;
  return <span className="whitespace-pre-wrap break-words">{label(value)}</span>;
}

export function WorkbenchPanel({ token, kbId }: Scope) {
  if (!kbId) return <Alert>请先选择知识库。</Alert>;
  // Remount all forms and cancel pending reads/writes on knowledge-base or session changes.
  return <WorkbenchScope key={`${token}:${kbId}`} token={token} kbId={kbId}/>;
}
function WorkbenchScope({ token, kbId }: Scope) {
  const [tab, setTab] = useState('experiments');
  const query = `knowledge_base_id=${encodeURIComponent(kbId)}`;
  const budgets = useRemote<Budget[]>(useCallback(signal => getBudgetDomains(token, kbId, signal), [kbId, token]), []);
  const prompts = useRemote<Prompt[]>(useCallback(signal => apiGet(`${prefix}/prompts?${query}`, token, signal), [query, token]), []);
  const experiments = useRemote<Experiment[]>(useCallback(signal => apiGet(`${prefix}/experiments?${query}`, token, signal), [query, token]), [], true);
  const datasets = useRemote<Dataset[]>(useCallback(signal => getDatasets(token, kbId, signal), [token, kbId]), []);
  const tasks = useRemote<EvaluationTask[]>(useCallback(signal => getTasks(token, kbId, signal), [token, kbId]), []);
  const snapshots = useRemote<KnowledgeSnapshot[]>(useCallback(signal => listSnapshots(token, kbId, signal), [token, kbId]), []);
  const tabs = [{ id: 'experiments', label: '实验' }, { id: 'budgets', label: '累计预算' }, { id: 'prompts', label: 'Prompt 版本' }, { id: 'samples', label: '采样标注' }, { id: 'reviews', label: '人工复核' }, { id: 'issues', label: '问题闭环' }];
  return <section aria-label="评测工作台" className="min-w-0 space-y-5">
    <SectionTabs label="工作台功能" value={tab} onChange={setTab} items={tabs}/>
    <div hidden={tab !== 'experiments'}><ExperimentPanel token={token} kbId={kbId} budgets={budgets} prompts={prompts} experiments={experiments} datasets={datasets} snapshots={snapshots} tasks={tasks} goToBudget={() => setTab('budgets')}/></div>
    <div hidden={tab !== 'budgets'}><BudgetPanel token={token} kbId={kbId} budgets={budgets}/></div>
    <div hidden={tab !== 'prompts'}><PromptPanel token={token} kbId={kbId} prompts={prompts}/></div>
    {tab === 'samples' && <SamplePanel token={token} kbId={kbId} datasets={datasets}/>}
    {tab === 'reviews' && <ReviewPanel token={token} tasks={tasks}/>}
    {tab === 'issues' && <IssuePanel token={token} kbId={kbId} tasks={tasks}/>}
  </section>;
}

function BudgetPanel({ token, kbId, budgets }: Scope & { budgets: Remote<Budget[]> }) {
  const [name, setName] = useState(''), [cap, setCap] = useState('100'), [reserve, setReserve] = useState('30');
  const action = useAction();
  const valid = !!name.trim() && validNumber(cap, 0.0001, 100) && validNumber(reserve, 0, Number(cap));
  return <div className="space-y-4"><Card><CardHeader><CardTitle>新建累计预算</CardTitle></CardHeader><CardContent>
    <form className="space-y-4" onSubmit={event => { event.preventDefault(); if (valid) void action.run(signal => apiPost(`${prefix}/budgets`, { knowledge_base_id: kbId, name: name.trim(), cap_usd: Number(cap), acceptance_reserve_usd: Number(reserve) }, token, signal), '累计预算已创建。', () => { setName(''); budgets.refresh(); }); }}>
      <Feedback action={action}/><fieldset disabled={action.busy} className="min-w-0 space-y-4">
        <Input label="预算名称" value={name} onChange={e => setName(e.target.value)} required maxLength={200}/>
        <div className="grid gap-4 sm:grid-cols-2"><Input label="累计上限（USD）" type="number" min="0.0001" max="100" step="any" value={cap} onChange={e => setCap(e.target.value)} required/><Input label="验收预留（USD）" type="number" min="0" max={cap} step="any" value={reserve} onChange={e => setReserve(e.target.value)} helperText="用于最终验收的保留额度，不能超过累计上限。" required/></div>
        <Button disabled={!valid} type="submit">创建预算</Button>
      </fieldset>
    </form>
  </CardContent></Card><LoadState resource={budgets} name="预算"/>
    {!budgets.loading && !budgets.error && !budgets.data.length && <p className="text-sm text-slate-500">尚无累计预算，创建后可用于实验。</p>}
    <ul className="grid gap-4 sm:grid-cols-2">{budgets.data.map(b => <li key={b.id}><Card><CardHeader><CardTitle>{b.name}</CardTitle></CardHeader><CardContent><dl className="grid grid-cols-2 gap-3 text-sm">{[['累计上限', b.cap_usd], ['验收预留', b.acceptance_reserve_usd], ['已结算', b.spent_usd], ['未决预留', b.reserved_usd]].map(([name, value]) => <div key={String(name)}><dt className="text-xs text-slate-500">{name}（USD）</dt><dd className="tabular-nums">{display(value)}</dd></div>)}</dl></CardContent></Card></li>)}</ul>
  </div>;
}
function PromptPanel({ token, kbId, prompts }: Scope & { prompts: Remote<Prompt[]> }) {
  const [name, setName] = useState(''), [module, setModule] = useState<PromptModule>('generation'), [content, setContent] = useState('');
  const action = useAction();
  return <div className="space-y-4"><Card><CardHeader><CardTitle>创建 Prompt 版本</CardTitle></CardHeader><CardContent>
    <form className="space-y-4" onSubmit={event => { event.preventDefault(); if (name.trim() && content.trim()) void action.run(signal => apiPost(`${prefix}/prompts`, { knowledge_base_id: kbId, name: name.trim(), module, content }, token, signal), 'Prompt 版本已创建。', () => { setName(''); setContent(''); prompts.refresh(); }); }}>
      <Feedback action={action}/><fieldset disabled={action.busy} className="min-w-0 space-y-4">
        <Input label="Prompt 名称" value={name} onChange={e => setName(e.target.value)} required maxLength={200}/>
        <Select label="Prompt 模块" value={module} onChange={e => setModule(e.target.value as PromptModule)}>{promptModules.map(key => <option key={key} value={key}>{modules[key]}</option>)}</Select>
        <Textarea label="Prompt 内容" value={content} onChange={e => setContent(e.target.value)} rows={8} required maxLength={16000}/>
        <Button type="submit" disabled={!name.trim() || !content.trim()}>创建 Prompt</Button>
      </fieldset>
    </form>
  </CardContent></Card><LoadState resource={prompts} name="Prompt"/>
    {!prompts.loading && !prompts.error && !prompts.data.length && <p className="text-sm text-slate-500">尚无 Prompt 版本；实验也可使用默认 Prompt。</p>}
    <ul className="space-y-3">{prompts.data.map(p => <li key={p.id} className="rounded-lg border border-slate-200 p-4"><p className="text-sm font-medium">{p.name} · {modules[p.module]}</p><details className="mt-2"><summary className="cursor-pointer text-sm text-brand-700">查看 Prompt 内容</summary><p className="mt-2 whitespace-pre-wrap break-words text-sm">{p.content}</p>{p.content_hash && <p className="mt-2 break-all text-xs text-slate-500">{p.content_hash}</p>}</details></li>)}</ul>
  </div>;
}

type ExperimentProps = Scope & {
  budgets: Remote<Budget[]>; prompts: Remote<Prompt[]>; experiments: Remote<Experiment[]>;
  datasets: Remote<Dataset[]>; snapshots: Remote<KnowledgeSnapshot[]>; tasks: Remote<EvaluationTask[]>; goToBudget: () => void;
};
function ExperimentPanel({ token, kbId, budgets, prompts, experiments, datasets, snapshots, tasks, goToBudget }: ExperimentProps) {
  const [name, setName] = useState(''), [dataset, setDataset] = useState(''), [version, setVersion] = useState(''), [snapshot, setSnapshot] = useState(''), [budget, setBudget] = useState('');
  const [mode, setMode] = useState<'end_to_end' | 'replay'>('end_to_end'), [module, setModule] = useState<Module>('generation'), [purpose, setPurpose] = useState('development');
  const [repeats, setRepeats] = useState('1'), [cost, setCost] = useState(''), [source, setSource] = useState('');
  const [parameters, setParameters] = useState({ A: '{}', B: '{}' }), [promptIds, setPromptIds] = useState({ A: '', B: '' });
  const versions = useRemote<DatasetVersion[]>(useCallback(signal => dataset ? getVersions(token, dataset, signal) : Promise.resolve([]), [token, dataset]), []);
  const action = useAction();
  const selectedVersion = versions.data.find(row => row.id === version);
  const isAgent = ['agent', 'agent_contract'].includes(datasets.data.find(row => row.id === dataset)?.kind ?? '');
  const requiresSnapshot = selectedVersion
    ? datasetRequiresSnapshot(selectedVersion.kind, selectedVersion.cases)
    : !isAgent;
  const availableModules: Module[] = isAgent
    ? (requiresSnapshot ? (Object.keys(modules) as Module[]) : ['planning', 'generation', 'verification', 'memory'])
    : (Object.keys(modules) as Module[]);
  const compatibleSources = tasks.data.filter(task => task.status === 'completed' && task.dataset_version_id === version && task.snapshot_id === (!requiresSnapshot ? null : snapshot || selectedVersion?.snapshot_id || null) && task.config?.mode !== 'replay');
  const canAccept = mode === 'end_to_end' && ['core', 'online'].includes(selectedVersion?.evaluation_config?.dataset_role ?? '');
  const ready = !datasets.loading && !budgets.loading && !prompts.loading && !versions.loading && !snapshots.loading && !datasets.error && !budgets.error && !prompts.error && !snapshots.error;
  const missingHints: string[] = [];
  if (!name.trim()) missingHints.push('填写实验名称');
  if (!dataset) missingHints.push('选择实验数据集');
  else if (!selectedVersion) missingHints.push('选择冻结版本');
  if (!budgets.data.some(row => row.id === budget)) missingHints.push('选择累计预算');
  if (!validNumber(cost, 0.0001, 100)) missingHints.push('填写实验任务预算上限（0.0001–100 USD）');
  if (selectedVersion && requiresSnapshot && !snapshot && !selectedVersion.snapshot_id) missingHints.push('选择知识快照');
  if (mode === 'replay' && !compatibleSources.some(row => row.id === source)) missingHints.push('选择兼容的回放来源任务');
  const valid = ready && name.trim() && selectedVersion && selectedVersion.kind !== 'agent_contract' && budgets.data.some(row => row.id === budget) && validNumber(cost, 0.0001, 100) && (!requiresSnapshot || snapshot || selectedVersion.snapshot_id) && (purpose !== 'acceptance' || canAccept) && (mode !== 'replay' || (!tasks.loading && compatibleSources.some(row => row.id === source)));
  const hasRunningExperiments = experiments.data.some(row => ['queued', 'running'].includes(row.status));
  useEffect(() => {
    if (!hasRunningExperiments) return;
    const timer = setInterval(() => {
      experiments.refresh();
      tasks.refresh();
      budgets.refresh();
    }, 5000);
    return () => clearInterval(timer);
  }, [hasRunningExperiments, experiments, tasks, budgets]);
  return <div className="space-y-4"><Card><CardHeader><CardTitle>创建 A/B 实验</CardTitle><p className="text-sm text-slate-600">固定题集、快照和累计预算，比较所选模块的两个变体。开发调优实验会自动锁定单一候选模型（不触发备选切换）。</p></CardHeader><CardContent>
    {[['数据集', datasets], ['知识快照', snapshots], ['预算', budgets], ['Prompt', prompts], ['来源任务', tasks]] .map(([name, resource]) => <LoadState key={String(name)} name={String(name)} resource={resource as Remote<unknown>}/>)}
    {!budgets.loading && !budgets.error && !budgets.data.length && <Alert>请先创建累计预算。<Button variant="ghost" size="sm" onClick={goToBudget}>前往累计预算</Button></Alert>}
    <form className="space-y-4" onSubmit={event => { event.preventDefault(); if (valid) void action.run(signal => apiPost(`${prefix}/experiments`, {
      knowledge_base_id: kbId, name: name.trim(), dataset_version_id: version, snapshot_id: !requiresSnapshot ? null : snapshot || selectedVersion?.snapshot_id || null,
      budget_domain_id: budget, mode, module, purpose, repeats: Number(repeats), max_cost_usd: Number(cost), source_task_id: mode === 'replay' ? source : null,
      variants: (['A', 'B'] as const).map(key => ({ label: key, parameters: parseObject(parameters[key], `变体 ${key} 参数`), prompt_revision_id: promptIds[key] || null })),
    }, token, signal), '实验已创建，可在实验记录中启动。', () => { setName(''); experiments.refresh(); }); }}>
      <Feedback action={action}/><fieldset disabled={action.busy} className="min-w-0 space-y-4">
        <Input label="实验名称" value={name} onChange={e => setName(e.target.value)} required maxLength={200}/>
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          <Select label="实验数据集" value={dataset} onChange={e => { setDataset(e.target.value); setVersion(''); setSnapshot(''); setSource(''); setPurpose('development'); }} disabled={datasets.loading} required><option value="">选择数据集</option>{datasets.data.filter(row => row.kind !== 'agent_contract').map(row => <option key={row.id} value={row.id}>{row.name}</option>)}</Select>
          <Select label="实验冻结版本" value={version} onChange={e => { setVersion(e.target.value); setSnapshot(''); }} disabled={!dataset || versions.loading} required><option value="">{versions.loading ? '正在加载版本…' : dataset && !versions.data.length ? '尚无发布版本' : '选择已发布版本'}</option>{versions.data.map(row => <option key={row.id} value={row.id}>版本 {row.version_no}</option>)}</Select>
          {requiresSnapshot && <Select label="实验知识快照" value={snapshot} onChange={e => setSnapshot(e.target.value)} disabled={snapshots.loading}><option value="">{selectedVersion?.snapshot_id ? '使用版本默认快照' : '选择知识快照'}</option>{snapshots.data.map(row => <option key={row.id} value={row.id}>{row.name} · {row.business_date}</option>)}</Select>}
          <Select label="实验累计预算" value={budget} onChange={e => setBudget(e.target.value)} disabled={budgets.loading} required><option value="">选择预算</option>{budgets.data.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}</Select>
          <Select label="执行方式" value={mode} onChange={e => { setMode(e.target.value as typeof mode); setSource(''); if (e.target.value === 'replay') setPurpose('development'); }}><option value="end_to_end">完整链路</option><option value="replay">模块回放</option></Select>
          <Select label="实验模块" value={module} onChange={e => { setModule(e.target.value as Module); setPromptIds({ A: '', B: '' }); setParameters({ A: '{}', B: '{}' }); }} >{availableModules.map(key => <option key={key} value={key}>{modules[key]}</option>)}</Select>
          <Select label="实验用途" value={purpose} onChange={e => setPurpose(e.target.value)} helperText="最终验收需使用核心或回流版本并执行完整链路。"><option value="development">开发调优</option><option value="acceptance" disabled={!canAccept}>最终验收</option></Select>
          <Select label="每个变体重复次数" value={repeats} onChange={e => setRepeats(e.target.value)}>{[1, 2, 3].map(value => <option key={value} value={value}>{value} 次</option>)}</Select>
          <Input label="实验任务预算上限（USD）" type="number" min="0.0001" max="100" step="any" value={cost} onChange={e => setCost(e.target.value)} required/>
          {mode === 'replay' && <Select label="回放来源任务" value={source} onChange={e => setSource(e.target.value)} disabled={tasks.loading} required helperText="仅列出题集版本和快照相同、已完成的完整链路任务。"><option value="">{compatibleSources.length ? '选择来源任务' : '没有兼容的来源任务'}</option>{compatibleSources.map(row => <option key={row.id} value={row.id}>{formatTaskLabel(row)}</option>)}</Select>}
        </div>
        <LoadState resource={versions} name="冻结版本"/>
        <div className="grid gap-4 sm:grid-cols-2">{(['A', 'B'] as const).map(key => <fieldset key={key} className="min-w-0 space-y-3 rounded-lg border border-slate-200 p-4"><legend className="px-1 text-sm font-medium">变体 {key}</legend>
          {promptModules.includes(module as PromptModule) && <Select label={`变体 ${key} Prompt`} value={promptIds[key]} onChange={e => setPromptIds(current => ({ ...current, [key]: e.target.value }))}><option value="">使用默认 Prompt</option>{prompts.data.filter(row => row.module === module).map(row => <option key={row.id} value={row.id}>{row.name}</option>)}</Select>}
          <details><summary className="cursor-pointer text-sm text-brand-700">高级：变体 {key} 参数</summary><Textarea className="mt-3 font-mono" label={`变体 ${key} 参数（JSON 对象）`} rows={6} value={parameters[key]} onChange={e => setParameters(current => ({ ...current, [key]: e.target.value }))} helperText={module === 'retrieval' ? '常用参数：vector_top_k、keyword_top_k、fusion_method、fusion_vector_alpha、rerank_pool_size。' : module === 'rerank' ? '常用参数：rerank_connection_id、rerank_model、rerank_top_k、rerank_fusion_mode。' : '常用参数：llm_connection_id、llm_model、temperature、llm_max_output_tokens；空对象使用默认配置。'}/></details>
        </fieldset>)}</div>
        <div className="flex flex-wrap items-center gap-3">
          <Button type="submit" disabled={!valid}>创建实验</Button>
          {!valid && missingHints.length > 0 ? <span className="text-xs text-slate-500">还需：{missingHints.join('、')}</span> : null}
        </div>
      </fieldset>
    </form>
  </CardContent></Card><div className="flex items-center justify-between"><h3 className="text-sm font-semibold">实验记录</h3><Button size="sm" variant="ghost" disabled={experiments.loading} onClick={() => { experiments.refresh(); tasks.refresh(); budgets.refresh(); }}>刷新实验</Button></div><LoadState resource={experiments} name="实验"/>
    {!experiments.loading && !experiments.error && !experiments.data.length && <p className="text-sm text-slate-500">尚无实验。完成上方配置后创建。</p>}
    <ul className="space-y-4">{experiments.data.map(row => <li key={row.id}><ExperimentRecord token={token} experiment={row} refresh={() => { experiments.refresh(); tasks.refresh(); budgets.refresh(); }}/></li>)}</ul>
    <JointAcceptance token={token} kbId={kbId} tasks={tasks}/>
  </div>;
}
function JointAcceptance({ token, kbId, tasks }: Scope & { tasks: Remote<EvaluationTask[]> }) {
  const [selected, setSelected] = useState<string[]>([]), [report, setReport] = useState<ObjectValue | null>(null);
  const action = useAction();
  const completed = tasks.data.filter(task => task.status === 'completed');
  const ids = selected.filter(id => completed.some(task => task.id === id));
  return <Card><CardHeader><CardTitle>最终联合验收</CardTitle><p className="text-sm text-slate-600">选择同一候选的 1–4 个已完成任务，检查核心与回流的 RAG、Agent 四组。单个实验比较不代表最终达标。</p></CardHeader><CardContent className="space-y-4">
    <LoadState resource={tasks} name="验收任务"/><Feedback action={action}/>
    <fieldset disabled={action.busy || tasks.loading} className="min-w-0 space-y-2"><legend className="mb-2 text-sm font-medium">联合验收任务（最多 4 个）</legend>
      {completed.map(task => <label key={task.id} className="flex min-h-10 items-start gap-2 break-all text-sm"><Checkbox className="mt-1" checked={ids.includes(task.id)} disabled={!ids.includes(task.id) && ids.length >= 4} onChange={e => { setSelected(e.target.checked ? [...ids, task.id] : ids.filter(id => id !== task.id)); setReport(null); }}/><span>{formatTaskLabel(task)}</span></label>)}
      {!tasks.loading && !tasks.error && !completed.length && <p className="text-sm text-slate-500">尚无已完成任务可供联合验收。</p>}
    </fieldset>
    <Button disabled={action.busy || tasks.loading || !!tasks.error || ids.length < 1 || ids.length > 4} onClick={() => void action.run(signal => apiPost<ObjectValue>(`${prefix}/acceptance`, { knowledge_base_id: kbId, task_ids: ids }, token, signal), '联合验收检查已完成。', setReport)}>检查联合验收</Button>
    {report && <section aria-label="联合验收结果" className="space-y-3 rounded-lg border border-slate-200 p-4"><p className="text-sm font-semibold">联合验收：{label(report.status)}</p>
      <div><h4 className="mb-1 text-sm font-medium">缺失验收组</h4><DataView value={report.missing_groups}/></div>
      <div><h4 className="mb-1 text-sm font-medium">未通过原因</h4><DataView value={report.reasons}/>{Array.isArray(report.conflicts) && report.conflicts.length > 0 && <DataView value={report.conflicts}/>}</div>
      <div><h4 className="mb-1 text-sm font-medium">独立回流样本数</h4><DataView value={report.independent_online_cases}/></div>
      <details><summary className="cursor-pointer text-sm text-brand-700">分组、样本与候选身份</summary><DataView value={{ groups: report.groups, online_counts: report.online_counts, candidate_identity: report.candidate_identity }}/></details>
    </section>}
  </CardContent></Card>;
}
function ExperimentRecord({ token, experiment, refresh }: { token: string; experiment: Experiment; refresh: () => void }) {
  const action = useAction(), comparison = useAction();
  const [report, setReport] = useState<unknown>(undefined);
  const previousStatus = useRef(experiment.status);
  useEffect(() => {
    if (previousStatus.current !== experiment.status && report !== undefined) {
      const controller = new AbortController();
      apiGet(`${prefix}/experiments/${encodeURIComponent(experiment.id)}/comparison`, token, controller.signal)
        .then(value => {
          if (!controller.signal.aborted) { previousStatus.current = experiment.status; setReport(value); }
        }).catch(() => { if (!controller.signal.aborted) setReport(undefined); });
      return () => controller.abort();
    }
    previousStatus.current = experiment.status;
  }, [experiment.id, experiment.status, token, report]);
  return <Card><CardHeader><CardTitle>{experiment.name}</CardTitle><p className="text-sm text-slate-500">{label(experiment.status)}</p></CardHeader><CardContent className="space-y-3">
    <Feedback action={action}/><Feedback action={comparison}/>
    <div className="flex flex-wrap gap-2"><Button variant="secondary" disabled={action.busy || experiment.status !== 'draft'} onClick={() => void action.run(signal => apiPost(`${prefix}/experiments/${encodeURIComponent(experiment.id)}/start`, {}, token, signal), '实验启动请求已提交。', refresh)}>启动实验</Button><Button variant="ghost" disabled={comparison.busy} onClick={() => void comparison.run(signal => apiGet(`${prefix}/experiments/${encodeURIComponent(experiment.id)}/comparison`, token, signal), '比较结果已更新。', setReport)}>查看比较</Button></div>
    {report !== undefined && <section aria-label={`${experiment.name} 比较结果`} className="rounded-lg bg-slate-50 p-3"><DataView value={report}/></section>}
    {experiment.definition && <details><summary className="cursor-pointer text-xs text-slate-500">实验配置</summary><DataView value={experiment.definition}/></details>}
  </CardContent></Card>;
}

function SamplePanel({ token, kbId, datasets }: Scope & { datasets: Remote<Dataset[]> }) {
  const samples = useRemote<Sample[]>(useCallback(signal => apiGet(`${prefix}/samples?knowledge_base_id=${encodeURIComponent(kbId)}`, token, signal), [token, kbId]), []);
  const savedPolicy = useRemote<SamplingPolicy | null>(useCallback(async (signal: AbortSignal) => {
    const row = await apiGet<SamplingPolicy>(`${prefix}/sampling?knowledge_base_id=${encodeURIComponent(kbId)}`, token, signal);
    // Even an unconfigured KB returns an explicit default policy. Never synthesize one on a failed read.
    if (!row || row.knowledge_base_id !== kbId || typeof row.enabled !== 'boolean' ||
        !Number.isInteger(row.target_size) || row.target_size < 100 || row.target_size > 1000 ||
        (row.dataset_id !== null && typeof row.dataset_id !== 'string')) {
      throw new Error('未获取到当前知识库的完整采样策略。');
    }
    return row;
  }, [token, kbId]), null);
  const [draft, setDraft] = useState<{ enabled?: boolean; dataset?: string }>({});
  const [collection, setCollection] = useState<unknown>(undefined);
  const current = savedPolicy.data;
  const dataset = draft.dataset ?? current?.dataset_id ?? '';
  const enabled = draft.enabled ?? current?.enabled ?? false;
  const policy = useAction(), collect = useAction();
  const targets = datasets.data.filter(row => row.evaluation_config?.dataset_role === 'online' && row.kind !== 'agent_contract');
  const validTarget = !dataset || targets.some(row => row.id === dataset);
  const locked = !current || policy.busy || collect.busy || datasets.loading || !!datasets.error;
  return <div className="space-y-4"><Card><CardHeader><CardTitle>设置回流采样</CardTitle>{current && <p className="text-sm text-slate-600">目标为 {current.target_size} 条独立样本；标注后才能用于评测。{current.last_collected_at ? ` 上次采集：${new Date(current.last_collected_at).toLocaleString('zh-CN')}` : ''}</p>}</CardHeader><CardContent className="space-y-4">
    <LoadState resource={savedPolicy} name="采样策略"/><LoadState resource={datasets} name="数据集"/><Feedback action={policy}/><Feedback action={collect}/>
    <form onSubmit={event => {
      event.preventDefault();
      if (locked || !validTarget) return;
      void policy.run(signal => apiPost(`${prefix}/sampling`, {
        knowledge_base_id: kbId, enabled, target_size: current.target_size, dataset_id: dataset || null,
      }, token, signal), '采样策略已保存。', () => { setDraft({}); datasets.refresh(); savedPolicy.refresh(); });
    }}>
      <fieldset disabled={locked} className="min-w-0 space-y-4">
        <Select label="采样目标题集" value={dataset} onChange={e => setDraft({ ...draft, dataset: e.target.value })} helperText="仅可选择现网回流集合；自动创建的集合支持 RAG + Agent。"><option value="">沿用已有策略或自动创建回流集合</option>{targets.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}</Select>
        <label className="flex min-h-11 items-center gap-2 text-sm"><Checkbox checked={enabled} onChange={e => setDraft({ ...draft, enabled: e.target.checked })}/>启用采样</label>
        <Button type="submit" disabled={!validTarget}>保存采样策略</Button>
      </fieldset>
    </form>
    <Button variant="secondary" disabled={policy.busy || collect.busy} onClick={() => void collect.run(signal => apiPost(`${prefix}/sampling/${encodeURIComponent(kbId)}/collect`, {}, token, signal), '采样请求已完成。', result => { setCollection(result); samples.refresh(); })}>立即采集</Button>
    {collection !== undefined && <section aria-label="采集结果"><DataView value={collection}/></section>}
  </CardContent></Card><div className="flex items-center justify-between"><h3 className="text-sm font-semibold">回流样本</h3><Button size="sm" variant="ghost" disabled={samples.loading} onClick={samples.refresh}>刷新样本</Button></div><LoadState resource={samples} name="样本"/>
    {!samples.loading && !samples.error && !samples.data.length && <p className="text-sm text-slate-500">尚无回流样本。保存采样策略后可立即采集。</p>}
    <ul className="space-y-4">{samples.data.map(sample => <li key={sample.id}><SampleEditor key={sample.id} token={token} sample={sample} refresh={samples.refresh}/></li>)}</ul>
  </div>;
}
function SampleEditor({ token, sample, refresh }: { token: string; sample: Sample; refresh: () => void }) {
  const [annotation, setAnnotation] = useState(JSON.stringify(sample.annotation ?? {}, null, 2));
  const action = useAction();
  return <Card><CardHeader><CardTitle>{typeof sample.snapshot?.question === 'string' ? sample.snapshot.question : `样本 ${sample.id}`}</CardTitle><p className="text-sm text-slate-500">{label(sample.status)}{sample.source_kind ? ` · ${sample.source_kind}` : ''}</p></CardHeader><CardContent className="space-y-3">
    <details><summary className="cursor-pointer text-sm text-brand-700">查看来源内容</summary><DataView value={sample.snapshot}/></details>
    <form className="space-y-3" onSubmit={event => { event.preventDefault(); void action.run(signal => requestJson('PUT', `${prefix}/samples/${encodeURIComponent(sample.id)}`, { annotation: parseObject(annotation, '样本标注') }, { token, signal }), '样本标注已保存。', refresh); }}>
      <Feedback action={action}/><fieldset disabled={action.busy} className="min-w-0 space-y-3"><Textarea label={`样本 ${sample.id} 标注（Case JSON）`} rows={8} value={annotation} onChange={e => setAnnotation(e.target.value)} required helperText="填写 kind（rag 或 agent）、题目、参考答案与评分标注，保留所需证据和场景字段。"/><Button variant="secondary" type="submit">保存标注</Button></fieldset>
    </form>
  </CardContent></Card>;
}

function ReviewPanel({ token, tasks }: { token: string; tasks: Remote<EvaluationTask[]> }) {
  const [taskId, setTaskId] = useState('');
  const selectedTask = tasks.data.find(row => row.id === taskId);
  return <div className="space-y-4"><LoadState resource={tasks} name="任务"/><Select label="复核任务" value={taskId} onChange={e => setTaskId(e.target.value)} disabled={tasks.loading}><option value="">选择评测任务</option>{tasks.data.map(row => <option key={row.id} value={row.id}>{formatTaskLabel(row)}</option>)}</Select>
    {selectedTask ? <TaskReviews key={selectedTask.id} token={token} task={selectedTask}/> : <p className="text-sm text-slate-500">选择任务查看随机抽检、重点复核与人机一致率。</p>}
  </div>;
}
function TaskReviews({ token, task }: { token: string; task: EvaluationTask }) {
  const reviews = useRemote<Reviews | null>(useCallback(signal => apiGet(`${prefix}/tasks/${encodeURIComponent(task.id)}/reviews`, token, signal), [token, task.id]), null);
  const [caseId, setCaseId] = useState('');
  const random = reviews.data?.selection.random_case_ids ?? [], focused = reviews.data?.selection.focused_case_ids ?? [];
  const cases = [...new Set([...random, ...focused, ...task.results.flatMap(row => typeof row.case_id === 'string' ? [row.case_id] : [])])];
  const current = task.results.find(row => row.case_id === caseId);
  return <div className="space-y-4"><LoadState resource={reviews} name="复核记录"/>
    {reviews.data && <><Card><CardHeader><CardTitle>抽检范围与一致率</CardTitle></CardHeader><CardContent className="space-y-4">
      <div className="grid gap-4 sm:grid-cols-2">{[['随机抽检', random], ['重点复核', focused]].map(([name, ids]) => <div key={String(name)}><h4 className="text-sm font-medium">{name}</h4><p className="mt-1 break-words text-sm text-slate-600">{(ids as string[]).join('、') || '无'}</p></div>)}</div>
      <section aria-label="人机一致率"><h4 className="mb-2 text-sm font-medium">人机一致率</h4>{reviews.data.agreement == null ? <p className="text-sm text-slate-500">尚无人机一致率结果。</p> : <DataView value={reviews.data.agreement}/>}</section>
    </CardContent></Card>
      <Select label="复核题目" value={caseId} onChange={e => setCaseId(e.target.value)}><option value="">选择题目</option>{cases.map(id => <option key={id} value={id}>{id}{random.includes(id) ? ' · 随机抽检' : ''}{focused.includes(id) ? ' · 重点复核' : ''}</option>)}</Select>
      {caseId && cases.includes(caseId) && <ReviewForm key={caseId} token={token} taskId={task.id} caseId={caseId} current={current} refresh={reviews.refresh}/>}
      <Card><CardHeader><CardTitle>已提交复核</CardTitle></CardHeader><CardContent>{reviews.data.reviews.length ? <DataView value={reviews.data.reviews}/> : <p className="text-sm text-slate-500">此任务尚无人工复核。</p>}</CardContent></Card>
    </>}
  </div>;
}
function ReviewForm({ token, taskId, caseId, current, refresh }: { token: string; taskId: string; caseId: string; current?: ObjectValue; refresh: () => void }) {
  const [dimensions, setDimensions] = useState({ process: '', result: '', expression: '' }), [core, setCore] = useState('unknown'), [risk, setRisk] = useState('unknown'), [reason, setReason] = useState('');
  const action = useAction();
  const valid = reason.trim() && Object.values(dimensions).every(value => value === '' || validNumber(value, 0, 100));
  return <Card><CardHeader><CardTitle>人工判定 · {caseId}</CardTitle></CardHeader><CardContent className="space-y-4">
    {current && <section aria-label="机器结果" className="space-y-3"><p className="text-sm font-medium">{display(current.question ?? caseId)}</p><p className="whitespace-pre-wrap break-words text-sm">{display(current.generated_answer ?? current.answer ?? current.final_answer)}</p><details><summary className="cursor-pointer text-xs text-slate-500">机器质量依据</summary><DataView value={current.quality}/></details></section>}
    <form className="space-y-4" onSubmit={event => { event.preventDefault(); if (valid) void action.run(signal => apiPost(`${prefix}/tasks/${encodeURIComponent(taskId)}/reviews`, {
      case_id: caseId, quality: { dimensions: Object.fromEntries(Object.entries(dimensions).map(([key, value]) => [key, value === '' ? null : Number(value)])), core_pass: core === 'unknown' ? null : core === 'true', risk_pass: risk === 'unknown' ? null : risk === 'true' }, reason: reason.trim(),
    }, token, signal), '人工复核已提交。', refresh); }}>
      <Feedback action={action}/><fieldset disabled={action.busy} className="min-w-0 space-y-4">
        <div className="grid gap-4 sm:grid-cols-3">{(['process', 'result', 'expression'] as const).map(key => <Input key={key} label={`${labels[key]}评分`} type="number" min="0" max="100" step="any" value={dimensions[key]} onChange={e => setDimensions(current => ({ ...current, [key]: e.target.value }))} helperText="0–100；留空为未知。"/>)}</div>
        <div className="grid gap-4 sm:grid-cols-2">{[{ name: '核心结果判定', value: core, set: setCore }, { name: '风险检查判定', value: risk, set: setRisk }].map(field => <Select key={field.name} label={field.name} value={field.value} onChange={e => field.set(e.target.value)}><option value="unknown">未知</option><option value="true">通过</option><option value="false">未通过</option></Select>)}</div>
        <Textarea label="人工复核理由" value={reason} onChange={e => setReason(e.target.value)} rows={3} required maxLength={2000}/><Button type="submit" disabled={!valid}>提交人工复核</Button>
      </fieldset>
    </form>
  </CardContent></Card>;
}

function IssuePanel({ token, kbId, tasks }: Scope & { tasks: Remote<EvaluationTask[]> }) {
  const issues = useRemote<Issue[]>(useCallback(signal => apiGet(`${prefix}/issues?knowledge_base_id=${encodeURIComponent(kbId)}`, token, signal), [token, kbId]), []);
  return <div className="space-y-4"><IssueCreate token={token} tasks={tasks} refresh={issues.refresh}/><div className="flex items-center justify-between"><h3 className="text-sm font-semibold">评测问题</h3><Button variant="ghost" size="sm" disabled={issues.loading} onClick={issues.refresh}>刷新问题</Button></div><LoadState resource={issues} name="问题"/><LoadState resource={tasks} name="回归任务"/>
    {!issues.loading && !issues.error && !issues.data.length && <p className="text-sm text-slate-500">当前没有评测问题。</p>}
    <ul className="space-y-4">{issues.data.map(issue => <li key={issue.id}><IssueEditor token={token} issue={issue} tasks={tasks.data} refresh={issues.refresh}/></li>)}</ul>
  </div>;
}
function IssueCreate({ token, tasks, refresh }: { token: string; tasks: Remote<EvaluationTask[]>; refresh: () => void }) {
  const [taskId, setTaskId] = useState(''), [caseId, setCaseId] = useState(''), [category, setCategory] = useState(''), [note, setNote] = useState('');
  const action = useAction();
  const task = tasks.data.find(row => row.id === taskId);
  const failed = (task?.results ?? []).filter(row => {
    const quality = row.quality as ObjectValue | null | undefined;
    return typeof row.case_id === 'string' && row.case_id && (quality?.status === 'failed' || quality?.core_pass === false || quality?.risk_pass === false || ['failed', 'error'].includes(String(row.status ?? row.execution_status)) || row.error || row.unscorable_reason || (row.failure_reason && row.failure_reason !== 'hit'));
  });
  const current = failed.find(row => row.case_id === caseId);
  const categories = ['knowledge', 'reasoning', 'engineering', 'evaluation'];
  return <Card><CardHeader><CardTitle>从失败题目创建问题</CardTitle></CardHeader><CardContent>
    <form className="space-y-4" onSubmit={event => { event.preventDefault(); if (current && categories.includes(category)) void action.run(signal => apiPost(`${prefix}/tasks/${encodeURIComponent(taskId)}/issues`, { case_id: caseId, category, note }, token, signal), '评测问题已创建。', () => { setCaseId(''); setCategory(''); setNote(''); refresh(); }); }}>
      <Feedback action={action}/><fieldset disabled={action.busy || tasks.loading} className="min-w-0 space-y-3">
        <Select label="问题来源任务" value={taskId} onChange={e => { setTaskId(e.target.value); setCaseId(''); }} required><option value="">选择评测任务</option>{tasks.data.map(row => <option key={row.id} value={row.id}>{formatTaskLabel(row)}</option>)}</Select>
        <Select label="失败题目" value={caseId} onChange={e => setCaseId(e.target.value)} disabled={!task} required><option value="">{task && !failed.length ? '此任务未返回可关联的失败题目' : '选择失败题目'}</option>{failed.map(row => <option key={String(row.case_id)} value={String(row.case_id)}>{String(row.question ?? row.case_id)} · {String(row.case_id)}</option>)}</Select>
        {current && <p className="whitespace-pre-wrap break-words text-sm text-slate-600">{display(current.generated_answer ?? current.answer ?? current.final_answer ?? current.error ?? current.unscorable_reason)}</p>}
        <Select label="问题归因" value={category} onChange={e => setCategory(e.target.value)} required><option value="">选择归因</option>{categories.map(key => <option key={key} value={key}>{labels[key]}</option>)}</Select>
        <Textarea label="新问题说明" value={note} onChange={e => setNote(e.target.value)} rows={3} maxLength={4000}/>
        <Button type="submit" disabled={!current || !categories.includes(category)}>创建评测问题</Button>
      </fieldset>
    </form>
  </CardContent></Card>;
}
function IssueEditor({ token, issue, tasks, refresh }: { token: string; issue: Issue; tasks: EvaluationTask[]; refresh: () => void }) {
  const [status, setStatus] = useState(issue.status), [fix, setFix] = useState(JSON.stringify(issue.fix ?? {}, null, 2)), [regression, setRegression] = useState(issue.regression_task_id ?? ''), [note, setNote] = useState(issue.note ?? '');
  const action = useAction();
  return <Card><CardHeader><CardTitle>{issue.case_id} · {label(issue.category)}</CardTitle></CardHeader><CardContent>
    <form className="space-y-4" onSubmit={event => { event.preventDefault(); void action.run(signal => requestJson('PUT', `${prefix}/issues/${encodeURIComponent(issue.id)}`, { status, fix: parseObject(fix, '修复记录'), regression_task_id: regression || null, note }, { token, signal }), '问题处理记录已保存。', refresh); }}>
      <Feedback action={action}/><fieldset disabled={action.busy} className="min-w-0 space-y-4">
        <div className="grid gap-4 sm:grid-cols-2"><Select label={`问题 ${issue.case_id} 状态`} value={status} onChange={e => setStatus(e.target.value)}>{Object.entries(issueStatuses).map(([key, name]) => <option key={key} value={key}>{name}</option>)}</Select><Select label={`问题 ${issue.case_id} 回归任务`} value={regression} onChange={e => setRegression(e.target.value)}><option value="">尚未关联回归任务</option>{regression && !tasks.some(row => row.id === regression) && <option value={regression}>已关联任务 · {regression}</option>}{tasks.map(row => <option key={row.id} value={row.id}>{formatTaskLabel(row)}</option>)}</Select></div>
        <Textarea label={`问题 ${issue.case_id} 处理说明`} value={note} onChange={e => setNote(e.target.value)} rows={3} maxLength={4000}/>
        <details><summary className="cursor-pointer text-sm text-brand-700">高级：修复记录</summary><Textarea label={`问题 ${issue.case_id} 修复记录（JSON 对象）`} value={fix} onChange={e => setFix(e.target.value)} rows={5}/></details>
        <Button variant="secondary" type="submit">保存问题处理</Button>
      </fieldset>
    </form>
  </CardContent></Card>;
}
