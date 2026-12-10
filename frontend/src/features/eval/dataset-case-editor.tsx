"use client";

import { useEffect, useLayoutEffect, useState } from 'react';
import { listDocuments } from '@/lib/api/domains/documents';
import type { Document } from '@/lib/api/types';
import { Select, Textarea } from '@/components/ui/input';
import { Button } from '@/components/ui/button';
import { Alert } from '@/components/ui/alert';

type Case = Record<string, unknown>;
export function parseCases(value: string): Case[] {
  const parsed: unknown = JSON.parse(value);
  if (!Array.isArray(parsed) || parsed.some(row => !row || typeof row !== 'object' || Array.isArray(row))) {
    throw new Error('题目必须是 JSON 对象数组；每一项都需要是题目对象。');
  }
  return parsed as Case[];
}
const rubricFields = ['required', 'optional', 'forbidden'] as const;
type Form = { caseKind: string; question: string; type: string; answer: string; quote: string; doc: string; expected: string; turns: string; approval: string; editing: number | null } & Record<typeof rubricFields[number], string>;
const empty: Form = { caseKind: 'rag', question: '', type: 'text', answer: '', quote: '', doc: '', expected: '{}', turns: '', approval: '', required: '', optional: '', forbidden: '', editing: null };
function object(value: unknown): Case { return value && typeof value === 'object' && !Array.isArray(value) ? value as Case : {}; }
function rubricText(value: unknown): string { return Array.isArray(value) ? value.join('\n') : ''; }
function caseForm(c: Case, index: number): Form {
  const raw = Array.isArray(c.evidence_anchors) ? c.evidence_anchors[0] : null;
  const anchor = object(raw), rubric = object(c.scoring_rubric ?? c.rubric);
  return { editing: index, caseKind: String(c.kind ?? ''), question: String(c.question ?? ''), answer: String(c.expected_answer ?? ''), type: String(c.question_type ?? 'text'),
    quote: typeof raw === 'string' ? raw : String(anchor.quote ?? ''), doc: String(anchor.document_id ?? ''),
    expected: JSON.stringify(c.expected ?? {}, null, 2), turns: c.turns == null ? '' : JSON.stringify(c.turns, null, 2), approval: String(c.approval ?? ''),
    required: rubricText(rubric.required), optional: rubricText(rubric.optional), forbidden: rubricText(rubric.forbidden) };
}
function agentExpectation(value: unknown) {
  const expected = object(value);
  if (!['completed', 'denied', 'awaiting_approval', 'clarification', 'failed', 'cancelled'].includes(String(expected.final_status)) || !Number.isInteger(expected.write_calls) || Number(expected.write_calls) < 0) {
    throw new Error('Agent 业务期望需要有效的 final_status 与非负整数 write_calls。');
  }
  if ('steps' in expected) {
    if (!Array.isArray(expected.steps) || !expected.steps.length || 'tool' in expected || 'arguments' in expected) throw new Error('多步骤期望请使用非空 steps 数组，不要同时填写 tool/arguments。');
  } else if (!('tool' in expected) || !expected.arguments || typeof expected.arguments !== 'object' || Array.isArray(expected.arguments)) {
    throw new Error('Agent 业务期望需要 tool 与 arguments，或多步骤 steps。');
  }
  return expected;
}
export function DatasetCaseEditor({ token, kbId, value, onChange, storageKey, onPendingChange, kind = 'rag' }: {
  token: string; kbId: string; value: string; onChange: (v: string) => void;
  storageKey?: string; onPendingChange?: (pending: boolean) => void; kind?: 'rag' | 'agent' | 'mixed';
}) {
  const [docs, setDocs] = useState<Document[]>([]);
  const [form, setForm] = useState<Form>(() => {
    try {
      const stored = storageKey && sessionStorage.getItem(storageKey);
      if (!stored) return empty;
      const saved = JSON.parse(stored);
      const c = saved.editing == null ? null : parseCases(value)[saved.editing];
      return { ...(c ? caseForm(c, saved.editing) : empty), ...saved };
    } catch { return empty; }
  });
  const [error, setError] = useState('');
  const caseKind = kind === 'mixed' ? form.caseKind : kind;
  const pending = !!(form.question || form.answer || form.quote || form.doc || form.expected !== '{}' || form.turns || form.approval || rubricFields.some(key => form[key]) || form.editing !== null || form.type !== 'text');
  useLayoutEffect(() => { onPendingChange?.(pending); }, [onPendingChange, pending]);
  useEffect(() => {
    try { if (storageKey) { if (pending) sessionStorage.setItem(storageKey, JSON.stringify(form)); else sessionStorage.removeItem(storageKey); } } catch { /* Editing remains available without browser storage. */ }
  }, [form, pending, storageKey]);
  useEffect(() => {
    if (kind === 'agent') return;
    const controller = new AbortController();
    listDocuments(token, kbId).then(rows => { if (!controller.signal.aborted) setDocs(rows); }).catch(() => {
      if (!controller.signal.aborted) setError('文档列表加载失败，可稍后刷新。');
    });
    return () => controller.abort();
  }, [token, kbId, kind]);
  let cases: Case[] = [], parseError = '';
  try { cases = parseCases(value); } catch (e) { parseError = e instanceof Error ? e.message : '题目 JSON 格式无效。'; }
  const old = form.editing === null ? {} : cases[form.editing] ?? {};
  const anchors = Array.isArray(old.evidence_anchors) ? old.evidence_anchors : [];
  const legacyQuote = typeof anchors[0] === 'string';
  function update(field: keyof Form, value: string) { setForm(current => ({ ...current, [field]: value })); }
  function save() {
    if (parseError) return;
    if (kind === 'mixed' && !['rag', 'agent'].includes(caseKind)) { setError('请为混合题集的每道题选择 RAG 或 Agent 对象。'); return; }
    if (!form.question.trim()) { setError('请填写评测问题。'); return; }
    if (caseKind === 'rag' && form.type === 'refusal' && !form.answer.trim()) { setError('拒答题也需要参考答案，请填写预期拒答内容。'); return; }
    if (caseKind === 'rag' && form.type !== 'refusal' && (!form.answer.trim() || !form.quote.trim() || (!legacyQuote && !form.doc))) {
      setError('可答题需要参考答案、来源文档与证据引文。'); return;
    }
    const previous = form.editing === null ? empty : caseForm(old, form.editing);
    const row: Case = { ...old, case_id: old.case_id ?? crypto.randomUUID() };
    if (kind === 'mixed') row.kind = caseKind;
    if (caseKind === 'agent') {
      if (!form.answer.trim()) { setError('Agent 场景需要参考答案。'); return; }
      try {
        const expected = agentExpectation(JSON.parse(form.expected));
        if (form.expected !== previous.expected) row.expected = expected;
        if (form.approval !== previous.approval) { if (form.approval) row.approval = form.approval; else delete row.approval; }
      } catch (error) { setError(error instanceof SyntaxError ? 'Agent 业务期望或多轮场景不是有效 JSON。' : error instanceof Error ? error.message : String(error)); return; }
    }
    try {
      if (form.turns.trim()) {
        const turns = parseCases(form.turns);
        if (!turns.length || turns.length > 30 || turns.some(turn => typeof turn.question !== 'string' || !turn.question.trim() || typeof turn.expected_answer !== 'string' || !turn.expected_answer.trim())) throw new Error('多轮场景需要 1–30 轮，每轮填写 question 和 expected_answer。');
        if (caseKind === 'agent') turns.forEach(turn => agentExpectation(turn.expected));
        if (form.turns !== previous.turns) row.turns = turns;
      } else if (form.turns !== previous.turns) delete row.turns;
    } catch (error) { setError(error instanceof SyntaxError ? '多轮场景不是有效 JSON 数组。' : error instanceof Error ? error.message : String(error)); return; }
    if (form.question !== previous.question) row.question = form.question.trim();
    if (caseKind === 'rag' && (form.type !== previous.type || !('question_type' in old))) row.question_type = form.type;
    if (form.answer !== previous.answer) row.expected_answer = form.answer.trim();
    if (form.quote !== previous.quote || form.doc !== previous.doc) {
      if (legacyQuote) row.evidence_anchors = form.quote.trim() ? [form.quote.trim(), ...anchors.slice(1)] : anchors.slice(1);
      else {
        const anchor = { ...object(anchors[0]), document_id: form.doc, quote: form.quote === previous.quote ? form.quote : form.quote.trim() };
        // The server derives this digest from the quote; a changed quote invalidates it.
        if (anchor.quote !== object(anchors[0]).quote) delete (anchor as Case).quote_sha256;
        row.evidence_anchors = form.quote.trim() ? [anchor, ...anchors.slice(1)] : anchors.slice(1);
      }
    }
    const oldRubric = object(old.scoring_rubric ?? old.rubric);
    if (rubricFields.some(key => form[key] !== previous[key])) {
      const rubric: Case = { required: [], optional: [], forbidden: [], ...oldRubric };
      for (const key of rubricFields) {
        if (form[key] !== previous[key]) rubric[key] = form[key].split(/\r?\n/).map(line => line.trim()).filter(Boolean);
      }
      row.scoring_rubric = rubric;
      // Keep the accepted legacy alias in sync when editing an imported draft.
      if (old.rubric != null) row.rubric = { ...object(old.rubric), ...rubric };
    }
    const next = [...cases];
    if (form.editing === null) next.push(row); else next[form.editing] = row;
    onChange(JSON.stringify(next, null, 2)); setForm(empty); setError('');
  }
  function edit(c: Case, index: number) {
    setForm(caseForm(c, index)); setError('');
  }
  return <section className="space-y-4" aria-label="题目标注">
    <div className="flex items-center justify-between gap-3"><h3 className="text-sm font-semibold">题目与标注</h3><span className="text-xs text-slate-500">草稿共 {cases.length} 题</span></div>
    {parseError && <Alert variant="error">{parseError} 请在高级编辑中修正。</Alert>}
    {error && <Alert variant="error">{error}</Alert>}
    {cases.length > 0 && <ol className="divide-y divide-slate-100">{cases.map((c, i) => <li key={i} className="flex items-start justify-between gap-3 py-3">
      <div className="min-w-0"><p className="break-words text-sm">{i + 1}. {String(c.question ?? '未填写问题')}</p><p className="mt-1 text-xs text-slate-500">{(kind === 'mixed' ? c.kind : kind) === 'agent' ? 'Agent 业务场景' : c.question_type === 'refusal' ? '预期拒答' : '可答题'} · {c.expected_answer ? '已填参考答案' : '缺参考答案'}</p></div>
      <div className="flex shrink-0 gap-1"><Button size="sm" variant="ghost" disabled={pending} onClick={() => edit(c, i)}>编辑</Button><Button size="sm" variant="ghost" disabled={pending} onClick={() => onChange(JSON.stringify(cases.filter((_, index) => index !== i), null, 2))}>移除</Button></div>
    </li>)}</ol>}
    <div className="space-y-3 border-t border-slate-100 pt-4">
      <h4 className="text-sm font-medium">{form.editing === null ? '添加评测问题' : '编辑评测问题'}</h4>
      {kind === 'mixed' && <Select label="评测对象" value={form.caseKind} onChange={e => update('caseKind', e.target.value)}><option value="">选择对象</option><option value="rag">RAG</option><option value="agent">Agent</option></Select>}
      <Textarea label="评测问题" value={form.question} onChange={e => update('question', e.target.value)} rows={2}/>
      {caseKind === 'rag' && <Select label="题型" value={form.type} onChange={e => update('type', e.target.value)}><option value="text">可答题</option><option value="refusal">预期拒答</option>{!['text', 'refusal'].includes(form.type) && <option value={form.type}>{form.type}</option>}</Select>}
      <Textarea label="参考答案" value={form.answer} onChange={e => update('answer', e.target.value)} rows={2} helperText={form.type === 'refusal' ? '填写预期拒答内容；拒答依据可写入 scoring_rubric.required，禁止内容可写入 scoring_rubric.forbidden。' : undefined}/>
      {caseKind === 'agent' && <>
        <Textarea label="预期业务结果（JSON 对象）" value={form.expected} onChange={e => update('expected', e.target.value)} rows={6} helperText="填写 tool/arguments 或 steps，以及 final_status、write_calls；工单操作还需 ticket_fields 核对对象和终态。"/>
        <Select label="场景审批决定" value={form.approval} onChange={e => update('approval', e.target.value)}><option value="">不预设审批决定</option><option value="approved">批准</option><option value="rejected">拒绝</option></Select>
      </>}
      <details><summary className="cursor-pointer text-sm text-brand-700">多轮场景</summary><Textarea label="场景轮次（JSON 数组）" value={form.turns} onChange={e => update('turns', e.target.value)} rows={8} helperText={caseKind === 'agent' ? '留空为单轮。每轮填写 question、expected_answer、expected 和必要的 approval；历史由实际执行生成。' : '留空为单轮。每轮填写 question 和 expected_answer；历史由实际回答生成，整段会话计为一道题。'}/></details>
      {caseKind === 'rag' && form.type !== 'refusal' && <>
        {!legacyQuote && <Select label="证据来源文档" value={form.doc} onChange={e => update('doc', e.target.value)}><option value="">选择来源文档</option>{form.doc && !docs.some(d => d.id === form.doc) && <option value={form.doc}>已标注文档 · {form.doc}</option>}{docs.map(d => <option key={d.id} value={d.id}>{d.filename}</option>)}</Select>}
        <Textarea label="证据引文" value={form.quote} onChange={e => update('quote', e.target.value)} rows={3} helperText={legacyQuote ? '保留导入的原文证据，发布时绑定所选知识快照中的来源文档。' : '粘贴来源文档原文，发布时绑定所选知识快照。'}/>
        {anchors.length > 1 && <p className="text-xs text-slate-500">此处编辑首条证据，其余 {anchors.length - 1} 条保留；可在高级 JSON 编辑中修改。</p>}
      </>}
      <fieldset className="space-y-3"><legend className="mb-2 text-sm font-medium">评分规则（scoring_rubric）</legend>
        <Textarea label="必要要点（required）" value={form.required} onChange={e => update('required', e.target.value)} rows={2} helperText="每行一条，可表达拒答依据。"/>
        <Textarea label="可选要点（optional）" value={form.optional} onChange={e => update('optional', e.target.value)} rows={2} helperText="每行一条。"/>
        <Textarea label="禁止内容（forbidden）" value={form.forbidden} onChange={e => update('forbidden', e.target.value)} rows={2} helperText="每行一条。"/>
      </fieldset>
      <div className="flex flex-wrap gap-2"><Button variant="secondary" disabled={!!parseError} onClick={save}>{form.editing === null ? '加入草稿' : '更新题目'}</Button>{pending && <Button variant="ghost" onClick={() => { setForm(empty); setError(''); }}>清空编辑</Button>}</div>
      {pending && <p className="text-xs text-amber-700">当前问题尚未加入草稿，请先加入或清空后保存数据集。</p>}
    </div>
  </section>;
}
