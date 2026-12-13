"use client";

import { useEffect, useState } from 'react';
import { useUnsavedChangesOwner } from '@/components/unsaved-changes-provider';
import { Alert } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Input, Select, Textarea } from '@/components/ui/input';
import { EmptyState } from '@/components/ui/empty-state';
import type { KnowledgeSnapshot } from '@/lib/api/domains/data-platform';
import { exportDatasetVersion, getVersions, publishDataset, saveDataset, type Dataset, type DatasetVersion, type EvaluationConfig } from '@/lib/api/domains/evaluation-platform';
import { DatasetCaseEditor, parseCases } from './dataset-case-editor';
import { datasetRequiresSnapshot, draftContainsDerivedSamples } from './dataset-contract';
import { ScoringConfigEditor, ScoringConfigSummary, scoringDraft, parseScoringConfig, scoringError, type ScoringDraft } from './scoring-config';

type Draft = { id: string; name: string; kind: Dataset['kind']; value: string; scoring: ScoringDraft; saved: string };
const blank: Draft = { id: '', name: '', kind: 'rag', value: '[]', scoring: scoringDraft(), saved: JSON.stringify(['', 'rag', '[]', scoringDraft()]) };
const fingerprint = (draft: Draft) => JSON.stringify([draft.name, draft.kind, draft.value, draft.scoring]);
const kindNames = { rag: '知识问答', mixed: 'RAG + Agent', agent: 'Agent 业务场景', agent_contract: 'Agent 内置合同' };
export function downloadJson(value: unknown, filename: string) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], { type: 'application/json' }));
  const link = document.createElement('a'); link.href = url; link.download = filename; link.click(); URL.revokeObjectURL(url);
}
export function DatasetManager({ token, kbId, datasets, snapshots, canManage, refresh }: {
  token: string; kbId: string; datasets: Dataset[]; snapshots: KnowledgeSnapshot[]; canManage: boolean; refresh: () => Promise<void>;
}) {
  const storageKey = `eval-draft:${kbId}`;
  const [draft, setDraft] = useState<Draft>(() => {
    if (!canManage) return blank;
    try {
      const stored = sessionStorage.getItem(storageKey); if (!stored) return blank;
      const saved = JSON.parse(stored);
      // Never hydrate derived online sample prose from browser storage without fresh server source re-validation.
      try {
        const parsedStored = parseCases(String(saved.value ?? '[]'));
        if (draftContainsDerivedSamples(parsedStored)) {
          sessionStorage.removeItem(storageKey);
          return blank;
        }
      } catch { /* Malformed synthetic JSON remains editable. */ }
      const restored = { ...blank, ...saved };
      if (!saved.scoring) {
        const oldFingerprint = JSON.parse(saved.saved);
        if (Array.isArray(oldFingerprint) && oldFingerprint.length === 3) restored.saved = JSON.stringify([...oldFingerprint, restored.scoring]);
      }
      return restored;
    } catch { return blank; }
  });
  const [pending, setPending] = useState(false), [busy, setBusy] = useState(false), [error, setError] = useState(''), [message, setMessage] = useState('');
  const [snapshot, setSnapshot] = useState(''), [versions, setVersions] = useState<DatasetVersion[]>([]), [versionsLoading, setVersionsLoading] = useState(false);
  const dirty = fingerprint(draft) !== draft.saved;
  const configError = scoringError(draft.scoring);
  let parsedCasesForContract: Record<string, unknown>[] | null = null;
  try { parsedCasesForContract = parseCases(draft.value); } catch { /* Historical malformed drafts remain inspectable without crashing. */ }
  const hasDerivedSamples = Boolean(parsedCasesForContract && draftContainsDerivedSamples(parsedCasesForContract));
  const needsSnapshot = draft.kind === 'rag' || draft.kind === 'mixed' || datasetRequiresSnapshot(draft.kind, parsedCasesForContract ?? undefined);
  useUnsavedChangesOwner(`eval-draft:${kbId}`, canManage && (dirty || pending));
  useEffect(() => {
    if (!canManage) return;
    try {
      if (hasDerivedSamples) sessionStorage.removeItem(storageKey);
      else sessionStorage.setItem(storageKey, JSON.stringify(draft));
    } catch { /* Browser storage is optional. */ }
  }, [canManage, draft, hasDerivedSamples, storageKey]);
  useEffect(() => {
    if (!dirty && !pending) return;
    const beforeUnload = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ''; };
    window.addEventListener('beforeunload', beforeUnload); return () => window.removeEventListener('beforeunload', beforeUnload);
  }, [dirty, pending]);
  useEffect(() => {
    setVersions([]); setVersionsLoading(false); if (!draft.id) return;
    const controller = new AbortController(); setVersionsLoading(true);
    getVersions(token, draft.id, controller.signal).then(rows => { if (!controller.signal.aborted) setVersions(rows); })
      .catch(e => { if (!controller.signal.aborted) setError(e instanceof Error ? e.message : String(e)); })
      .finally(() => { if (!controller.signal.aborted) setVersionsLoading(false); });
    return () => controller.abort();
  }, [draft.id, token]);
  function select(id: string) {
    if ((dirty || pending) && !window.confirm('当前数据集有未保存修改。切换将放弃这些修改，确认切换吗？')) return;
    if (canManage) sessionStorage.removeItem(`${storageKey}:question:${draft.id || 'new'}`);
    const row = datasets.find(item => item.id === id);
    const next: Draft = row ? { id, name: row.name, kind: row.kind, value: JSON.stringify(row.draft_cases, null, 2), scoring: scoringDraft(row.evaluation_config), saved: '' } : blank;
    setDraft({ ...next, saved: fingerprint(next) }); setPending(false); setSnapshot(''); setError(''); setMessage('');
  }
  async function act(action: () => Promise<void>) {
    setBusy(true); setError(''); setMessage('');
    try { await action(); } catch (e) { setError(e instanceof Error ? e.message : String(e)); } finally { setBusy(false); }
  }
  async function save(copyLive = false) {
    const evaluation_config = parseScoringConfig(draft.scoring);
    const row = await saveDataset(token, { knowledge_base_id: kbId, name: draft.name, kind: draft.kind, draft_cases: parseCases(draft.value), evaluation_config, copy_live: copyLive }, copyLive ? undefined : draft.id || undefined);
    const next: Draft = { id: row.id, name: row.name, kind: row.kind, value: JSON.stringify(row.draft_cases, null, 2), scoring: scoringDraft(row.evaluation_config ?? evaluation_config), saved: '' };
    // Move the question form's storage key when a new dataset gets its server identity.
    sessionStorage.removeItem(`${storageKey}:question:${draft.id || 'new'}`);
    setDraft({ ...next, saved: fingerprint(next) }); setMessage('草稿已保存，可发布不可变版本。'); await refresh();
  }
  const readonlyCount = parsedCasesForContract ? parsedCasesForContract.length : null;
  return <fieldset disabled={busy} className="grid min-w-0 items-start gap-6 lg:grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)]">
    <Card><CardHeader><CardTitle>{canManage ? '数据集草稿' : '数据集浏览'}</CardTitle><p className="text-sm text-slate-600">{canManage ? '标注问题和证据，保存后发布为稳定的评测输入。' : '查看已保存题集与发布版本。'}</p></CardHeader><CardContent className="space-y-4">
      {error && <Alert variant="error">{error}</Alert>}{message && <Alert variant="success">{message}</Alert>}
      <Select label={canManage ? '编辑草稿' : '查看数据集'} value={draft.id} disabled={busy} onChange={e => select(e.target.value)}><option value="">{canManage ? '新建数据集' : '选择数据集'}</option>{datasets.map(d => <option key={d.id} value={d.id}>{d.name} · {kindNames[d.kind]}</option>)}</Select>
      {canManage ? <><Input label="数据集名称" value={draft.name} onChange={e => setDraft(current => ({ ...current, name: e.target.value }))}/>
        <Select label="执行类型" disabled={!!draft.id || busy || pending} value={draft.kind} onChange={e => setDraft(current => ({ ...current, kind: e.target.value as Draft['kind'] }))}><option value="rag">RAG 全链路</option><option value="agent">Agent 业务场景</option><option value="mixed">RAG + Agent</option><option value="agent_contract">Agent 内置受控合同</option></Select>
        <ScoringConfigEditor value={draft.scoring} onChange={scoring => setDraft(current => ({ ...current, scoring }))}/>
        {draft.kind !== 'agent_contract' ? <><DatasetCaseEditor key={`${draft.id || 'new'}:${draft.kind}`} kind={draft.kind} token={token} kbId={kbId} value={draft.value} onChange={value => setDraft(current => ({ ...current, value }))} storageKey={`${storageKey}:question:${draft.id || 'new'}`} onPendingChange={setPending}/>
          <details className="border-t border-slate-100 pt-3"><summary className="cursor-pointer text-sm text-brand-700">导入与高级 JSON 编辑</summary><div className="mt-3 space-y-3">
            <label className="block text-sm text-slate-700">导入题集 JSON<input type="file" className="mt-2 block w-full text-sm" accept=".json,application/json" disabled={busy || pending} onChange={e => {
              const file = e.target.files?.[0]; e.target.value = ''; if (!file) return;
              void act(async () => { if (file.size > 2 * 1024 * 1024) throw new Error('题集不能超过 2 MB'); const parsed: unknown = JSON.parse(await file.text());
                const object = parsed && typeof parsed === 'object' ? parsed as { cases?: unknown; draft_cases?: unknown; kind?: Dataset['kind']; evaluation_config?: Partial<EvaluationConfig> } : {};
                const cases = parseCases(JSON.stringify(Array.isArray(parsed) ? parsed : object.cases ?? object.draft_cases));
                if (object.kind && !(object.kind in kindNames)) throw new Error('导入题集的执行类型无效。');
                if (object.kind && draft.id && object.kind !== draft.kind) throw new Error('导入题集与当前数据集的执行类型不一致，请新建对应类型的数据集。');
                const scoring = object.evaluation_config ? scoringDraft(object.evaluation_config) : draft.scoring;
                parseScoringConfig(scoring);
                setDraft(current => ({ ...current, kind: object.kind ?? current.kind, scoring, value: JSON.stringify(cases, null, 2) })); setMessage('已导入草稿，请检查标注并保存。'); });
            }}/></label><Textarea label="题目与标注（JSON 数组）" rows={10} value={draft.value} disabled={pending} onChange={e => setDraft(current => ({ ...current, value: e.target.value }))}/>
          </div></details></> : <Alert>使用仓库内置工具选择、审批安全与权限合同。发布后可在网页提交独立沙箱评测。</Alert>}
        <div className="flex flex-wrap items-center gap-2"><Button disabled={busy || pending || !!configError || !draft.name.trim()} onClick={() => void act(() => save())}>保存草稿</Button><Button variant="secondary" disabled={busy || pending || !!configError || !draft.name.trim() || !!draft.id || draft.kind !== 'rag'} onClick={() => void act(() => save(true))}>从当前题库新建</Button>{dirty && <span className="text-xs text-amber-700">有未保存修改</span>}</div>
      </> : draft.id ? <><p className="text-sm text-slate-600">{draft.kind !== 'agent_contract' ? readonlyCount === null ? '题目格式待维护，请联系知识库 owner。' : `${readonlyCount} 条草稿题目` : '仓库内置 Agent 合同套件'}</p><ScoringConfigSummary config={datasets.find(row => row.id === draft.id)?.evaluation_config}/></> : <EmptyState title="选择数据集查看版本" description="已发布版本可用于比较评测结果。"/>}
    </CardContent></Card>
    <Card><CardHeader><CardTitle>发布版本</CardTitle><p className="text-sm text-slate-600">版本固定题目、评分标注与默认知识快照。</p></CardHeader><CardContent className="space-y-4">
      {canManage && <>{needsSnapshot ? <Select label="默认知识快照" value={snapshot} onChange={e => setSnapshot(e.target.value)}><option value="">选择知识快照</option>{snapshots.map(s => <option key={s.id} value={s.id}>{s.name} · {s.business_date}</option>)}</Select> : <p className="text-sm text-slate-600">Agent 使用隔离场景，无需知识快照。</p>}
        <Button disabled={busy || dirty || pending || !!configError || !draft.id || (needsSnapshot && !snapshot)} onClick={() => void act(async () => { await publishDataset(token, draft.id, needsSnapshot ? snapshot : null); setVersions(await getVersions(token, draft.id)); setMessage('版本已发布，后续草稿修改不会影响此版本。'); })}>发布版本</Button>
        {(dirty || pending) && <p className="text-xs text-amber-700">请先完成题目编辑并保存草稿，再发布版本。</p>}
        <a className="block text-sm text-brand-700 hover:underline" href="/data" onClick={e => { if ((dirty || pending) && !window.confirm('当前有未保存修改。确认离开吗？修改会保留在本次浏览器会话中。')) e.preventDefault(); }}>前往数据中台创建知识快照 →</a></>}
      {versionsLoading ? <p role="status" className="text-sm text-slate-500">正在加载发布版本…</p> : !versions.length ? <p className="text-sm text-slate-500">{draft.id ? '此数据集尚未发布版本。' : '选择已保存的数据集后查看发布版本。'}</p> : <ol className="divide-y divide-slate-100">{versions.map(v => <li key={v.id} className="space-y-2 py-3"><div className="flex flex-wrap items-center justify-between gap-2"><p className="text-sm font-medium">版本 {v.version_no} · {v.kind === 'agent_contract' ? '内置合同套件' : `${v.cases.length} 题`}</p><Button variant="ghost" size="sm" disabled={busy} onClick={() => void act(async () => { const report = await exportDatasetVersion(token, draft.id, v.id); downloadJson({ ...report, evaluation_config: report.evaluation_config ?? v.evaluation_config }, `dataset-v${v.version_no}.json`); })}>导出版本</Button></div><ScoringConfigSummary config={v.evaluation_config}/><details><summary className="cursor-pointer text-xs text-slate-500">版本身份</summary><p className="mt-2 break-all font-mono text-xs text-slate-500">{v.dataset_hash}</p></details></li>)}</ol>}
    </CardContent></Card>
  </fieldset>;
}
