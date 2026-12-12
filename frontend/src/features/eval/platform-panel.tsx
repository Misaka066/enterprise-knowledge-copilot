"use client";

import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { EmptyState } from '@/components/ui/empty-state';
import { Select } from '@/components/ui/input';
import { SectionTabs } from '@/components/ui/section-tabs';
import { ListSkeleton } from '@/components/ui/skeleton';
import { StatusBadge } from '@/components/ui/status-badge';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import { listSnapshots, type KnowledgeSnapshot } from '@/lib/api/domains/data-platform';
import { getDatasets, getTasks, getPolicies, submitTask, cancelTask, savePolicy, deletePolicy, getReport, getMarkdownReport, reviewTask, importCIReport, type Dataset, type EvaluationTask, type RegressionPolicy } from '@/lib/api/domains/evaluation-platform';
import { DatasetManager, downloadJson } from './dataset-manager';
import { EvaluationSetup } from './evaluation-setup';
import { RegressionEvents } from './regression-events';
import { TaskMetrics, TaskComparison, formatTaskLabel, record, notApplicableLabel } from './task-results';
import { WorkbenchPanel } from './workbench-panel';

function downloadText(content: string, filename: string, mime = 'text/markdown;charset=utf-8') {
  const url = URL.createObjectURL(new Blob([content], { type: mime }));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

const tabs = ['数据集', '运行记录', '工作台', '对比分析', '自动回归'] as const;
export function displayValue(v: unknown): string { return v == null ? '未知' : typeof v === 'number' ? String(Math.round(v * 10000) / 10000) : typeof v === 'object' ? JSON.stringify(v) : String(v); }
const labels: Record<string, string> = { queued: '排队中', running: '运行中', completed: '执行完成', failed: '执行失败', cancel_requested: '正在取消', cancelled: '已取消', interrupted: '运行中断', input_unavailable: '输入已失效' };
const kinds: Record<string, string> = { mixed: 'RAG + Agent 评测', rag: '知识问答评测', agent: 'Agent 业务场景评测', agent_contract: 'Agent 合同评测', ci_report: '外部 CI 报告' };
const triggers: Record<string, string> = { knowledge: '知识变化', configuration: '模型与检索配置', deployment: '应用部署' };
const active = (task: EvaluationTask) => ['queued', 'running', 'cancel_requested'].includes(task.status);
export function failureText(code: string): string {
  const known: Record<string, string> = {
    experiment_requires_fixed_route: '最终验收需要固定路由，请关闭备用模型和精排切换。',
    acceptance_requires_complete_dataset: '最终验收需要运行完整题集。',
    scenario_generation_required: '多轮、混合和 Agent 场景需要启用生成与评分。',
    acceptance_requires_full_labeled_dataset: '验收需要完整核心或回流题集并开启生成与评分。',
    acceptance_requires_shared_budget_domain: '验收需要累计预算。',
    development_acceptance_leakage: '验收样本与开发历史重复，请修订题集。',
    input_unavailable: '输入来源已删除或失效，请创建新的知识快照后重跑。',
    evaluation_budget_exceeded: '任务预算不足，请检查费用后创建新任务。',
    evaluation_domain_budget_exceeded: '累计预算额度不足，请调整预算或创建新的累计预算。',
    permission_denied: '执行权限已变化，请检查知识库与 AI 消费权限。',
    configuration_changed: '运行配置已变化，请确认配置后重新提交。',
    worker_interrupted: '执行进程中断；已完成结果与费用已保留，请创建关联的新运行。',
    eval_judge_not_configured: '请先配置独立 Judge，再开启生成与 Judge 评分。',
    eval_judge_incomplete: 'Judge 配置不完整，请检查模型与连接配置。',
    eval_judge_pricing_not_configured: 'Judge 缺少费用配置，请配置后再提交。',
    evaluation_execution_revoked: '执行权限已撤销，任务停止新调用。',
    snapshot_required: '请先选择知识快照再提交。',
    snapshot_scope_mismatch: '知识快照必须属于当前知识库。',
    snapshot_graphrag_unsupported: '当前知识快照暂不支持与 GraphRAG 同时启用，请关闭 GraphRAG 后重试。',
    embedding_identity_mismatch: 'Embedding 配置已变化，请重建索引并创建新快照。',
    embedding_identity_unverified: '旧快照缺少可验证的 Embedding 身份，请重建索引并创建新快照。',
    experiment_model_unavailable: '所选实验模型不在该连接的可用模型目录中，请先在「模型与连接」刷新目录。',
    experiment_price_not_approved: '所选实验模型缺少已批准的价格依据，请先在「模型与连接」批准价格。',
    experiment_rerank_disabled: '当前平台未启用精排服务，请先在变体参数中指定精排连接。',
    online_dataset_requires_real_sources: '现网回流题集只能包含来自真实采样的已标注样本。',
    sampling_not_enabled: '请先勾选「启用采样」并保存采样策略后再立即采集。',
    dispatch_failed: '自动回归派发失败，请检查预算、快照与模型配置。',
  };
  return known[code] ?? code;
}
export function PlatformPanel({ token, kbId, canManage = true, initialTab, initialSnapshotId = '' }: { token: string; kbId: string; canManage?: boolean; initialTab?: string; initialSnapshotId?: string }) {
  return <PlatformScope key={`${token}:${kbId}:${canManage}:${initialTab ?? ''}:${initialSnapshotId}`} token={token} kbId={kbId} canManage={canManage} initialTab={initialTab} initialSnapshotId={initialSnapshotId}/>;
}
function PlatformScope({ token, kbId, canManage, initialTab, initialSnapshotId }: { token: string; kbId: string; canManage: boolean; initialTab?: string; initialSnapshotId: string }) {
  const allowedTabs = tabs.filter(t => canManage || !['自动回归', '工作台'].includes(t));
  const defaultTab = initialTab && (allowedTabs as readonly string[]).includes(initialTab) ? initialTab : (canManage ? '数据集' : '运行记录');
  const [tab, setTab] = useState<string>(defaultTab);
  const [datasets, setDatasets] = useState<Dataset[]>([]), [tasks, setTasks] = useState<EvaluationTask[]>([]), [policies, setPolicies] = useState<RegressionPolicy[]>([]), [snapshots, setSnapshots] = useState<KnowledgeSnapshot[]>([]);
  const [left, setLeft] = useState(''), [right, setRight] = useState(''), [busy, setBusy] = useState(false), [loading, setLoading] = useState(false), [error, setError] = useState(''), [message, setMessage] = useState('');
  const [pendingDeletePolicy, setPendingDeletePolicy] = useState<RegressionPolicy | null>(null);
  const scope = `${token}:${kbId}:${canManage}`;
  const scopeRef = useRef(scope), generation = useRef(0), controllerRef = useRef<AbortController | null>(null);
  scopeRef.current = scope;
  const load = useCallback(async () => {
    if (!kbId) return;
    const key = scope, request = ++generation.current;
    controllerRef.current?.abort(); const controller = new AbortController(); controllerRef.current = controller;
    try {
      const [d, t, p, s] = await Promise.all([getDatasets(token, kbId, controller.signal), getTasks(token, kbId, controller.signal), canManage ? getPolicies(token, kbId, controller.signal) : Promise.resolve([]), canManage ? listSnapshots(token, kbId, controller.signal) : Promise.resolve([])]);
      if (controller.signal.aborted || scopeRef.current !== key || request !== generation.current) return;
      setDatasets(d); setTasks(t); setPolicies(p); setSnapshots(s);
    } catch (e) { if (!controller.signal.aborted && scopeRef.current === key && request === generation.current) setError(failureText(e instanceof Error ? e.message : String(e))); }
  }, [token, kbId, canManage, scope]);
  useEffect(() => {
    scopeRef.current = scope;
    setDatasets([]); setTasks([]); setPolicies([]); setSnapshots([]); setError(''); setMessage(''); setLoading(!!kbId);
    void load().finally(() => { if (scopeRef.current === scope) setLoading(false); });
    return () => { controllerRef.current?.abort(); scopeRef.current = ''; };
  }, [load, kbId, scope]);
  useEffect(() => {
    if (!tasks.some(active)) return;
    const timer = setInterval(() => void load(), 3000); return () => clearInterval(timer);
  }, [tasks, load]);
  async function act(fn: () => Promise<unknown>, success?: string) {
    const key = scope; setBusy(true); setError(''); setMessage('');
    try { await fn(); if (scopeRef.current !== key) return; if (success) setMessage(success); await load(); }
    catch (e) { if (scopeRef.current === key) setError(failureText(e instanceof Error ? e.message : String(e))); }
    finally { if (scopeRef.current === key) setBusy(false); }
  }
  const a = tasks.find(t => t.id === left), b = tasks.find(t => t.id === right);
  return <section className="space-y-5" aria-label="评测中台">
    <div className="flex flex-wrap items-end justify-between gap-3"><SectionTabs label="评测平台功能" value={tab} onChange={value => { setTab(value); setMessage(''); setError(''); }} items={tabs.filter(t => canManage || !['自动回归', '工作台'].includes(t)).map(id => ({ id, label: id }))}/><Button variant="ghost" disabled={!kbId || loading || busy} onClick={() => void load()}>刷新</Button></div>
    {error && <Alert variant="error">{error}</Alert>}{message && <Alert variant="success">{message}</Alert>}
    {!kbId ? <Alert>请先选择知识库。</Alert> : <>
      {!canManage && <Alert>当前为只读浏览。题集管理、历史快照回放和自动规则需要知识库 owner 权限；模型调用另需 AI 消费权限。</Alert>}
      {loading ? <div role="status" aria-label="正在加载评测中台"><ListSkeleton/></div> : <>
        <div hidden={tab !== '数据集'}><DatasetManager key={`${kbId}:${canManage}`} token={token} kbId={kbId} datasets={datasets} snapshots={snapshots} canManage={canManage} refresh={load}/></div>
        <div hidden={tab !== '运行记录'} className="space-y-5">
          {canManage && <EvaluationSetup key={`run:${kbId}:${initialSnapshotId}`} token={token} kbId={kbId} active={tab === '运行记录'} datasets={datasets} snapshots={snapshots} tasks={tasks} mode="run" busy={busy} initialSnapshotId={initialSnapshotId} onSubmit={setup => act(() => submitTask(token, setup), '任务已提交，可离开页面后回来查看。')}/>}
          <Card><CardHeader><div className="flex flex-wrap items-center justify-between gap-3"><CardTitle>后台运行</CardTitle><span className="text-xs text-slate-500">{tasks.length} 次运行</span></div>{canManage && <details><summary className="cursor-pointer text-xs text-brand-700">导入外部 CI 报告</summary><label className="mt-3 block text-sm text-slate-600">导入 CI report.json<input className="mt-2 block w-full text-sm" type="file" accept=".json,application/json" disabled={busy} onChange={e => { const file = e.target.files?.[0]; e.target.value = ''; if (file) void act(async () => { if (file.size > 2 * 1024 * 1024) throw new Error('报告不能超过 2 MB'); await importCIReport(token, kbId, JSON.parse(await file.text())); }, 'CI 报告已导入，保留外部来源标记，不改变正式基线。'); }}/></label></details>}</CardHeader>
            {!tasks.length ? <CardContent><EmptyState title="还没有后台任务" description={canManage ? '选择已发布版本并设置预算，提交第一轮评测。' : '管理员提交评测后，可在此查看运行结果。'}/></CardContent> : <ol className="divide-y divide-slate-200">{tasks.map(t => {
              const gate = record(t.summary.gate), currentQuality = record(t.summary.quality), hasQuality = Object.keys(currentQuality).length > 0;
              const verdict = hasQuality ? currentQuality.status ?? 'unknown' : gate.status ?? (typeof gate.passed === 'boolean' ? gate.passed ? 'passed' : 'failed' : 'unknown');
              const quality: Record<string, string> = { passed: '质量通过', failed: '质量未通过', inconclusive: '质量证据不足', not_applicable: hasQuality ? '质量判定不适用' : notApplicableLabel(t), unknown: '质量待判定' };
              return <li key={t.id} className="space-y-3 p-4 sm:p-5"><div className="flex flex-wrap items-start justify-between gap-3"><div className="min-w-0 space-y-2"><div className="flex flex-wrap items-center gap-2"><h3 className="text-sm font-semibold">{kinds[t.kind] ?? t.kind}</h3><StatusBadge status={t.status}>{labels[t.status] ?? t.status}</StatusBadge><StatusBadge variant={verdict === 'passed' ? 'success' : verdict === 'failed' ? 'error' : 'neutral'}>{quality[String(verdict)] ?? String(verdict)}</StatusBadge></div><p className="text-xs text-slate-500">{new Date(t.created_at).toLocaleString('zh-CN')} · {t.id.slice(0, 8)} · 已记录 {t.results.length} 题</p><p className="text-xs text-slate-600">已结算 ${displayValue(t.spent_cost_usd)} · 预留 ${displayValue(t.reserved_cost_usd)} · 上限 ${displayValue(t.max_cost_usd)}</p></div>
                <div className="flex flex-wrap gap-1">{canManage && ['queued', 'running'].includes(t.status) && <Button variant="secondary" size="sm" disabled={busy} onClick={() => void act(() => cancelTask(token, t.id), '已请求取消，已完成结果与费用将保留。')}>取消任务</Button>}<Button variant="ghost" size="sm" disabled={busy} onClick={() => void act(async () => downloadJson(await getReport(token, t.id), `evaluation-${t.id}.json`))}>导出 JSON</Button><Button variant="ghost" size="sm" disabled={busy} onClick={() => void act(async () => downloadText(await getMarkdownReport(token, t.id), `evaluation-${t.id}.md`))}>导出 Markdown</Button>{canManage && !t.summary.reviewed_by && !active(t) && <Button variant="ghost" size="sm" disabled={busy} onClick={() => void act(() => reviewTask(token, t.id), '报告已标记为已阅；逐题质量复核请前往工作台。')}>标记报告已阅</Button>}{!!t.summary.reviewed_by && <StatusBadge variant="neutral">报告已阅</StatusBadge>}</div>
              </div>{t.error && <Alert variant="error">{failureText(t.error)}{Array.isArray(t.summary?.conflicts) && ` 冲突题号 ${t.summary.conflicts.map(c => c.case_id).join('、')}`}</Alert>}<details><summary className="cursor-pointer text-sm text-brand-700">指标与逐题结果</summary><TaskMetrics task={t}/></details></li>;
            })}</ol>}
          </Card>
        </div>
        {canManage && tab === '工作台' && <WorkbenchPanel token={token} kbId={kbId}/>}
        {tab === '对比分析' && <Card><CardHeader><CardTitle>对比两次运行</CardTitle><p className="text-sm text-slate-600">先检查题集、知识与评分条件，再解释指标变化。</p></CardHeader><CardContent className="space-y-5"><div className="grid gap-4 sm:grid-cols-2">{([{ value: left, setter: setLeft, label: '参考任务' }, { value: right, setter: setRight, label: '候选任务' }]).map(({ value, setter, label }) => <Select key={label} label={label} value={value} onChange={e => setter(e.target.value)}><option value="">选择任务</option>{tasks.map(t => <option key={t.id} value={t.id}>{formatTaskLabel(t)}</option>)}</Select>)}</div>{a && b ? <TaskComparison left={a} right={b}/> : <EmptyState iconType="search" title="选择参考与候选任务" description="查看指标、评分覆盖与可比性。知识或评分条件变化时，以报告的比较结论为准。"/>}</CardContent></Card>}
        {canManage && <div hidden={tab !== '自动回归'} className="space-y-5"><EvaluationSetup key={`policy:${kbId}`} token={token} kbId={kbId} datasets={datasets} snapshots={snapshots} tasks={tasks} mode="policy" busy={busy} onSubmit={setup => act(() => savePolicy(token, { knowledge_base_id: kbId, version_id: setup.dataset_version_id, snapshot_id: setup.snapshot_id, baseline_run_id: setup.baseline_run_id, enabled: false, triggers: ['knowledge', 'configuration', 'deployment'], max_cost_usd: setup.max_cost_usd, run_generation: setup.run_generation }), '回归规则已保存，当前关闭。确认输入与预算后可启用。')}/>
          <Card><CardHeader><CardTitle>回归规则</CardTitle><p className="text-sm text-slate-600">触发后产生报告与待处理项，由负责人复核。</p></CardHeader><CardContent>{!policies.length ? <EmptyState title="尚未配置自动回归" description="新规则默认关闭，启用后按配置变化自动运行。"/> : <ol className="divide-y divide-slate-100">{policies.map(p => <li key={p.id} className="space-y-2 py-4"><div className="flex items-start justify-between gap-3"><div className="min-w-0 space-y-2"><p className="break-words text-sm font-semibold">{p.dataset_name ?? '题集'} · 版本 {p.dataset_version_no ?? '未知'}</p><StatusBadge variant={p.enabled ? 'success' : 'neutral'}>{p.enabled ? '已启用' : '已关闭'}</StatusBadge><p className="text-sm text-slate-700">单次上限 ${displayValue(p.max_cost_usd)} · {p.dataset_kind === 'agent_contract' ? 'Agent 受控合同' : p.run_generation ? '含生成评分' : '仅检索'}</p><p className="text-xs text-slate-500">{p.triggers.map(t => triggers[t] ?? t).join(' · ')}</p><p className="break-words text-xs text-slate-500">{p.snapshot_name ?? (p.dataset_kind === 'agent_contract' ? '无需知识快照' : '版本默认快照')} · 负责人 {p.owner_email ?? '未知'}</p></div><div className="flex shrink-0 gap-2"><Button variant="secondary" size="sm" disabled={busy} onClick={() => void act(() => savePolicy(token, { ...p, enabled: !p.enabled }, p.id))}>{p.enabled ? '关闭规则' : '启用规则'}</Button><Button variant="danger-ghost" size="sm" disabled={busy} onClick={() => setPendingDeletePolicy(p)}>删除</Button></div></div><details><summary className="cursor-pointer text-xs text-slate-500">固定输入与规则身份</summary><dl className="mt-2 space-y-1 break-all text-xs text-slate-500"><div>规则：{p.id}</div><div>题集版本：{p.version_id}</div><div>知识快照：{p.snapshot_id ?? '不适用'}</div><div>对照运行：{p.baseline_run_id ?? '未设置'}</div></dl></details></li>)}</ol>}</CardContent></Card>{tab === '自动回归' && <RegressionEvents token={token} kbId={kbId}/>}
          <ConfirmDialog open={Boolean(pendingDeletePolicy)} title="删除自动回归规则" description="删除后将不再按该规则自动触发评测，已生成的历史报告与触发记录不受影响。" confirmLabel="确认删除规则" busy={busy} onConfirm={() => { if (!pendingDeletePolicy) return; const id = pendingDeletePolicy.id; setPendingDeletePolicy(null); void act(() => deletePolicy(token, id), '回归规则已删除。'); }} onClose={() => setPendingDeletePolicy(null)} />
        </div>}
      </>}
    </>}
  </section>;
}
