"use client";

import Link from "next/link";
import { SectionTabs } from "@/components/ui/section-tabs";
import { useUnsavedChanges } from "@/components/unsaved-changes-provider";
import { PlatformPanel } from "@/features/eval/platform-panel";
import { FormEvent, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import {
  createEvalQuestion,
  deleteEvalQuestion,
  getExperienceMetrics,
  listEvalQuestions,
  listEvalRuns,
  runEval,
  updateEvalQuestion,
} from "@/lib/api/domains/eval";
import { listDocuments } from "@/lib/api/domains/documents";
import { listKnowledgeBases } from "@/lib/api/domains/knowledge-bases";
import { experienceMetricItems } from "@/features/eval/experience-metrics";
import { AnchorEditor } from "@/features/eval/anchor-editor";
import {
  annotationSummary,
  documentAnchors,
  isPreviewRun,
  scoringCoverageOf,
  scoringCoverageText,
} from "@/features/eval/evidence";
import type { Document, EvalQuestion, EvalRun, EvidenceAnchor, ExperienceMetrics, KnowledgeBase } from "@/lib/api/types";
import { useAppSession } from "@/components/app-session-provider";
import { PageHeader } from "@/components/ui/page-header";
import { Input, Textarea, Select } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";
import { Disclosure } from "@/components/ui/disclosure";
import { Checkbox } from "@/components/ui/toggle";
import { ListSkeleton } from "@/components/ui/skeleton";
import { EmptyState } from "@/components/ui/empty-state";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Drawer } from "@/components/ui/drawer";

function formatDate(value: string) {
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
}

function formatMetric(value: number | null) {
  return value === null || Number.isNaN(value) ? "-" : value.toFixed(3);
}

function formatDelta(value: number | undefined) {
  if (value === undefined || Number.isNaN(value)) return "-";
  return (value > 0 ? "+" : "") + value.toFixed(3);
}

const annotationToneClass = {
  ok: "text-emerald-700",
  legacy: "text-amber-700",
  pending: "text-red-700",
  none: "text-slate-600",
} as const;

function isAbortError(error: unknown) {
  return error instanceof DOMException && error.name === "AbortError"
    || error instanceof Error && error.name === "AbortError";
}

/** I-07: the day the run judged document applicability on (runs before the wrap-up batch have none). */
function businessDateOf(run: EvalRun): string {
  const value = run.config?.business_date;
  return typeof value === "string" ? value : "";
}

function gateLabel(run: EvalRun) {
  if (run.gate?.status === "passed") return "通过";
  if (run.gate?.status === "failed") return "未通过";
  if (run.gate?.status === "not_applicable") return "不适用";
  return run.status;
}

function gateClass(run: EvalRun) {
  if (run.gate?.status === "passed") return "border-emerald-200 bg-emerald-50 text-emerald-700";
  if (run.gate?.status === "failed") return "border-red-200 bg-red-50 text-red-700";
  return "border-slate-200 bg-slate-50 text-slate-600";
}

function MetricGrid({ items, columns = 5 }: { items: Array<[string, string]>; columns?: 3 | 5 }) {
  const gridCols = columns === 5
    ? "grid-cols-2 sm:grid-cols-3 lg:grid-cols-5"
    : "grid-cols-2 sm:grid-cols-3";
  return (
    <dl className={`grid gap-px overflow-hidden rounded-lg border border-slate-200 bg-slate-200 ${gridCols}`}>
      {items.map(([label, value]) => (
        <div key={label} className="bg-white px-3.5 py-3">
          <dt className="text-xs text-slate-500">{label}</dt>
          <dd className="mt-1 font-mono text-sm font-semibold tabular-nums text-slate-950">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

function EvalPageContent() {
  const session = useAppSession();
  const searchParams = useSearchParams();
  const token = session.token;
  const workspaceId = session.currentWorkspaceId;
  const requestedKbId = searchParams.get("kb") ?? "";
  const requestedQuestion = searchParams.get("question");
  const requestedMode = searchParams.get("mode") ?? "";
  const requestedTab = searchParams.get("tab") ?? "";
  const requestedSnapshotId = searchParams.get("snapshot") ?? "";
  const initialPlatformTab = requestedTab === "runs"
    ? "运行记录"
    : requestedTab === "workbench"
      ? "工作台"
      : requestedTab === "compare"
        ? "对比分析"
        : requestedTab === "regression"
          ? "自动回归"
          : requestedTab === "datasets"
            ? "数据集"
            : undefined;
  const [platform, setPlatform] = useState(requestedMode !== "legacy");
  const [kbs, setKbs] = useState<KnowledgeBase[]>([]);
  const [kbId, setKbId] = useState("");
  const canUseEval = Boolean(!session.user?.is_demo && (session.user?.role === "admin" || kbs.length > 0 || session.currentWorkspace?.current_user_role === "owner" || session.currentWorkspace?.current_user_role === "admin"));
  const canManagePlatform = session.user?.role === "admin" || kbs.find(k => k.id === kbId)?.current_user_permission === "owner";
  const [questions, setQuestions] = useState<EvalQuestion[]>([]);
  const [runs, setRuns] = useState<EvalRun[]>([]);
  const [question, setQuestion] = useState("");
  const [createAnchors, setCreateAnchors] = useState<EvidenceAnchor[]>([]);
  const [expectedAnswer, setExpectedAnswer] = useState("");
  // W-05: documents for the anchor editor, loaded when a drawer first needs them.
  const [documents, setDocuments] = useState<Document[]>([]);
  const documentsKbRef = useRef("");
  const [annotating, setAnnotating] = useState<EvalQuestion | null>(null);
  const [annotationAnchors, setAnnotationAnchors] = useState<EvidenceAnchor[]>([]);
  const [annotationAnswer, setAnnotationAnswer] = useState("");
  const [topK, setTopK] = useState("8");
  const [runGeneration, setRunGeneration] = useState(false);
  // I-07: empty = judge document applicability on today's date.
  const [businessDate, setBusinessDate] = useState("");
  const [error, setError] = useState("");
  const [dialogError, setDialogError] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [running, setRunning] = useState(false);
  const [busyId, setBusyId] = useState("");
  const [pendingDelete, setPendingDelete] = useState<EvalQuestion | null>(null);
  const [notice, setNotice] = useState("");
  const [experience, setExperience] = useState<ExperienceMetrics | null>(null);
  const [activeTab, setActiveTab] = useState<"dataset" | "runs">("dataset");
  const [questionDrawerOpen, setQuestionDrawerOpen] = useState(false);
  const [selectedRun, setSelectedRun] = useState<EvalRun | null>(null);
  const { confirmNavigation } = useUnsavedChanges();
  useEffect(() => {
    if (!platform && requestedQuestion && questions.some(q => q.id === requestedQuestion)) {
      document.getElementById("question-" + requestedQuestion)?.scrollIntoView?.({ block: "center" });
    }
  }, [platform, requestedQuestion, questions, loading]);
  const contextKey = workspaceId + ":" + kbId;
  const contextKeyRef = useRef(contextKey);
  contextKeyRef.current = contextKey;
  const kbController = useRef<AbortController | null>(null);
  const loadController = useRef<AbortController | null>(null);
  const operationController = useRef<AbortController | null>(null);

  const runDisabledReason = !kbId
    ? "选择知识库后才能运行评测"
    : questions.length === 0
      ? "添加至少 1 个问题后才能运行评测"
      : "";

  const loadEval = useCallback(async (nextToken = token, nextKbId = kbId) => {
    if (!nextToken || !nextKbId) {
      setLoading(false);
      return;
    }
    loadController.current?.abort();
    const controller = new AbortController();
    loadController.current = controller;
    const requestKey = workspaceId + ":" + nextKbId;
    setError("");
    setLoading(true);
    try {
      const [nextQuestions, nextRuns] = await Promise.all([
        listEvalQuestions(nextToken, nextKbId, controller.signal),
        listEvalRuns(nextToken, nextKbId, controller.signal),
      ]);
      if (contextKeyRef.current !== requestKey) return;
      setQuestions(nextQuestions);
      setRuns(nextRuns);
    } catch (err) {
      if (isAbortError(err) || contextKeyRef.current !== requestKey) return;
      setError(err instanceof Error ? err.message : "评测数据加载失败");
    } finally {
      if (contextKeyRef.current === requestKey && loadController.current === controller) setLoading(false);
      if (loadController.current === controller) loadController.current = null;
    }
  }, [kbId, token, workspaceId]);

  useEffect(() => {
    kbController.current?.abort();
    const controller = new AbortController();
    kbController.current = controller;
    operationController.current?.abort();
    setKbs([]);
    setKbId("");
    setQuestions([]);
    setRuns([]);
    setExperience(null);
    setError("");
    setNotice("");
    setDialogError("");
    setPendingDelete(null);
    setBusyId("");
    setSaving(false);
    setRunning(false);
    setSelectedRun(null);
    if (!token || !workspaceId) {
      setLoading(false);
      return () => controller.abort();
    }
    setLoading(true);
    listKnowledgeBases(token, { workspaceId }, controller.signal)
      .then((items) => {
        if (contextKeyRef.current.split(":", 1)[0] !== workspaceId) return;
        setKbs(items);
        const selectedKb = items.some((item) => item.id === requestedKbId)
          ? requestedKbId
          : items[0]?.id ?? "";
        setKbId(selectedKb);
        if (!selectedKb) setLoading(false);
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        setError(err instanceof Error ? err.message : "知识库加载失败");
        setLoading(false);
      });
    return () => controller.abort();
  }, [requestedKbId, token, workspaceId]);

  useEffect(() => {
    if (token && kbId) void loadEval(token, kbId);
  }, [kbId, loadEval, token]);

  useEffect(() => {
    if (!token || !workspaceId || !canUseEval) {
      setExperience(null);
      return;
    }
    const controller = new AbortController();
    const requestKey = workspaceId;
    void getExperienceMetrics(token, workspaceId, controller.signal)
      .then((value) => {
        if (contextKeyRef.current.startsWith(requestKey + ":")) setExperience(value);
      })
      .catch((err) => {
        if (!isAbortError(err) && contextKeyRef.current.startsWith(requestKey + ":")) setExperience(null);
      });
    return () => controller.abort();
  }, [canUseEval, token, workspaceId]);

  function ensureDocuments() {
    if (!token || !kbId || documentsKbRef.current === kbId) return;
    const targetKbId = kbId;
    documentsKbRef.current = targetKbId;
    listDocuments(token, targetKbId)
      .then((items) => { if (documentsKbRef.current === targetKbId) setDocuments(items); })
      .catch(() => { if (documentsKbRef.current === targetKbId) documentsKbRef.current = ""; });
  }

  function openCreateDrawer() {
    ensureDocuments();
    setDialogError("");
    setQuestionDrawerOpen(true);
  }

  function openAnnotation(item: EvalQuestion) {
    ensureDocuments();
    setDialogError("");
    setAnnotating(item);
    setAnnotationAnchors(documentAnchors(item));
    setAnnotationAnswer(item.expected_answer ?? "");
  }

  function closeQuestionDrawer() {
    setDialogError("");
    setQuestionDrawerOpen(false);
  }

  function closeAnnotationDrawer() {
    setDialogError("");
    setAnnotating(null);
  }

  function changeDeleteDialog(item: EvalQuestion | null) {
    setDialogError("");
    setPendingDelete(item);
  }

  async function handleAnnotate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || !annotating) return;
    const requestKey = workspaceId + ":" + kbId;
    setSaving(true);
    setDialogError("");
    try {
      const updated = await updateEvalQuestion(token, annotating.id, {
        evidence_anchors: annotationAnchors,
        expected_answer: annotationAnswer.trim() || null,
      });
      if (contextKeyRef.current !== requestKey) return;
      setQuestions((current) => current.map((item) => (item.id === updated.id ? updated : item)));
      closeAnnotationDrawer();
      setNotice("证据标注已保存");
    } catch (err) {
      if (contextKeyRef.current !== requestKey) return;
      setDialogError(err instanceof Error ? err.message : "证据标注保存失败");
    } finally {
      if (contextKeyRef.current === requestKey) setSaving(false);
    }
  }

  function handleKbChange(nextKbId: string) {
    if (!confirmNavigation()) return;
    contextKeyRef.current = workspaceId + ":" + nextKbId;
    loadController.current?.abort();
    operationController.current?.abort();
    documentsKbRef.current = "";
    setDocuments([]);
    setAnnotating(null);
    setKbId(nextKbId);
    setQuestions([]);
    setRuns([]);
    setError("");
    setNotice("");
    setDialogError("");
    setLoading(false);
    setPendingDelete(null);
    setBusyId("");
    setSaving(false);
    setRunning(false);
    setSelectedRun(null);
  }

  function beginOperation() {
    operationController.current?.abort();
    const controller = new AbortController();
    operationController.current = controller;
    return controller;
  }

  async function handleCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || !kbId || !question.trim()) return;
    setSaving(true);
    setDialogError("");
    const targetKbId = kbId;
    const requestKey = workspaceId + ":" + targetKbId;
    const controller = beginOperation();
    try {
      const created = await createEvalQuestion(token, kbId, {
        question: question.trim(),
        evidence_anchors: createAnchors.length > 0 ? createAnchors : null,
        expected_answer: expectedAnswer.trim() || null,
      }, controller.signal);
      if (contextKeyRef.current !== requestKey) return;
      setQuestions((current) => [created, ...current]);
      setQuestion("");
      setCreateAnchors([]);
      setExpectedAnswer("");
      closeQuestionDrawer();
    } catch (err) {
      if (isAbortError(err)) {
        if (contextKeyRef.current === requestKey && operationController.current === controller) void loadEval(token, targetKbId);
        return;
      }
      if (contextKeyRef.current !== requestKey) return;
      setDialogError(err instanceof Error ? err.message : "评测问题创建失败");
    } finally {
      if (contextKeyRef.current === requestKey) setSaving(false);
      if (operationController.current === controller) operationController.current = null;
    }
  }

  async function handleDelete(questionId: string) {
    if (!token || !kbId) return;
    const targetKbId = kbId;
    const requestKey = workspaceId + ":" + targetKbId;
    const controller = beginOperation();
    setBusyId(questionId);
    setDialogError("");
    try {
      await deleteEvalQuestion(token, questionId, controller.signal);
      if (contextKeyRef.current !== requestKey) return;
      setQuestions((current) => current.filter((item) => item.id !== questionId));
      setNotice("评测问题已删除");
      changeDeleteDialog(null);
    } catch (err) {
      if (isAbortError(err)) {
        if (contextKeyRef.current === requestKey && operationController.current === controller) void loadEval(token, targetKbId);
        return;
      }
      if (contextKeyRef.current !== requestKey) return;
      setDialogError(err instanceof Error ? err.message : "评测问题删除失败");
    } finally {
      if (contextKeyRef.current === requestKey) setBusyId("");
      if (operationController.current === controller) operationController.current = null;
    }
  }

  async function handleRun() {
    if (!token || !kbId) return;
    const targetKbId = kbId;
    const requestKey = workspaceId + ":" + targetKbId;
    const controller = beginOperation();
    setRunning(true);
    setError("");
    try {
      const created = await runEval(token, targetKbId, {
        top_k: Number(topK) || undefined,
        run_generation: runGeneration,
        business_date: businessDate || undefined,
      }, controller.signal);
      if (contextKeyRef.current !== requestKey) return;
      setRuns((current) => [created, ...current]);
      setActiveTab("runs");
    } catch (err) {
      if (isAbortError(err)) {
        if (contextKeyRef.current === requestKey && operationController.current === controller) void loadEval(token, targetKbId);
        return;
      }
      if (contextKeyRef.current !== requestKey) return;
      setError(err instanceof Error ? err.message : "评测运行失败");
    } finally {
      if (contextKeyRef.current === requestKey) setRunning(false);
      if (operationController.current === controller) operationController.current = null;
    }
  }

  useEffect(() => () => {
    kbController.current?.abort();
    loadController.current?.abort();
    operationController.current?.abort();
  }, []);

  if (!token) {
    return (
      <main className="app-page app-page--narrow">
        <PageHeader title="评测中台" />
        <Alert variant="warning" className="mt-6">
          您当前未登录，请先
          <Link href="/login" className="mx-1 font-semibold text-brand-600 underline hover:text-brand-700">登录系统</Link>
          以使用评测。
        </Alert>
      </main>
    );
  }

  if (session.status === "loading") {
    return <main className="app-page"><ListSkeleton /></main>;
  }

  if (!canUseEval) {
    return <main className="app-page app-page--narrow"><PageHeader title="评测中台" /><Alert variant="error" className="mt-6">403 权限不足。评测只对拥有工作区管理权限的正式用户开放。</Alert></main>;
  }

  const selectedRunMetrics: Array<[string, string]> = selectedRun ? [
    ["Recall", formatMetric(selectedRun.recall_at_k)],
    ["Hit@K", formatMetric(selectedRun.hit_at_k)],
    ["NDCG@K", formatMetric(selectedRun.ndcg_at_k)],
    ["MRR", formatMetric(selectedRun.mrr)],
    ["Faithfulness", formatMetric(selectedRun.faithfulness)],
    ["引用准确率", formatMetric(selectedRun.citation_accuracy)],
    ["回答正确性", formatMetric(selectedRun.answer_correctness)],
    ["工具选择", formatMetric(selectedRun.tool_selection_accuracy)],
    ["审批安全", formatMetric(selectedRun.approval_safety_rate)],
    ["平均延迟", String(selectedRun.avg_latency_ms ?? 0) + "ms"],
    ["P95 延迟", selectedRun.p95_latency_ms == null ? "-" : String(selectedRun.p95_latency_ms) + "ms"],
    ["评测成本", selectedRun.total_cost == null ? "未统计" : "$" + selectedRun.total_cost.toFixed(4)],
  ] : [];

  return (
    <main className="app-page space-y-5">
      <PageHeader
        title="评测中台"
        description="管理版本化题集、后台运行与自动回归，追踪知识和应用质量。"
        actions={
          <Select
            aria-label="知识库"
            containerClassName="w-full sm:w-64"
            value={kbId}
            onChange={(event) => handleKbChange(event.target.value)}
          >
            <option value="">选择知识库</option>
            {kbs.map((kb) => <option key={kb.id} value={kb.id}>{kb.name}</option>)}
          </Select>
        }
      />
      <SectionTabs
        label="评测方式"
        value={platform ? "platform" : "legacy"}
        onChange={(value) => { if (confirmNavigation()) setPlatform(value === "platform"); }}
        items={[{ id: "platform", label: "版本化评测流水线" }, { id: "legacy", label: "即时评测与历史" }]}
      />
      {platform && <div className="space-y-4"><PlatformPanel key={contextKey} token={token!} kbId={kbId} canManage={canManagePlatform} initialTab={initialPlatformTab} initialSnapshotId={requestedSnapshotId} /></div>}
      <div hidden={platform} className="space-y-5">

      <section className="flex flex-wrap items-end gap-3 rounded-lg border border-slate-200 bg-white p-4">
        <Input
          id="eval-top-k"
          label="Top-K"
          containerClassName="w-24"
          value={topK}
          onChange={(event) => setTopK(event.target.value)}
          type="number"
          min={1}
          max={30}
        />
        <Input
          id="eval-business-date"
          label="适用期判断日（可选）"
          containerClassName="w-44"
          value={businessDate}
          onChange={(event) => setBusinessDate(event.target.value)}
          type="date"
        />
        <label className="flex h-10 cursor-pointer items-center gap-2 text-sm text-slate-700">
          <Checkbox checked={runGeneration} onChange={(event) => setRunGeneration(event.target.checked)} />
          生成质量评测
        </label>
        <div className="flex flex-wrap items-center gap-2 sm:ml-auto">
          <Button type="button" onClick={() => void handleRun()} disabled={running || Boolean(runDisabledReason)} loading={running}>运行评测</Button>
          {runDisabledReason ? <span className="text-xs text-slate-500">{runDisabledReason}</span> : null}
        </div>
      </section>

      {error ? <Alert variant="error" className="[overflow-wrap:anywhere]">{error}</Alert> : null}
      {notice ? <Alert variant="success" dismissible>{notice}</Alert> : null}

      {experience ? (
        <section aria-labelledby="experience-heading" className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <h2 id="experience-heading" className="text-base font-semibold text-slate-950">工作区体验摘要</h2>
            <span className="rounded bg-slate-100 px-2 py-0.5 text-xs text-slate-600">
              {experience.window.date_from || experience.window.date_to
                ? `${experience.window.date_from ?? "最早"} 至 ${experience.window.date_to ?? "今天"}`
                : "全部历史"}
            </span>
          </div>
          <Disclosure variant="inline" title="口径说明" summaryClassName="text-brand-700 hover:text-brand-800">
            <p className="max-w-2xl text-xs leading-relaxed text-slate-600">
              每个比率都标出分子/分母；核验通过只说明引用核验通过，不代表业务上回答正确；没有收到反馈的回答计为“未知”，不算成功。
            </p>
          </Disclosure>
          <MetricGrid items={experienceMetricItems(experience)} columns={5} />
        </section>
      ) : null}

      <div role="tablist" aria-label="评测内容" className="inline-flex items-center rounded-lg border border-slate-200 bg-slate-100/80 p-0.5">
        <button type="button" role="tab" aria-selected={activeTab === "dataset"} onClick={() => setActiveTab("dataset")} className={"min-h-8 rounded-md px-3 text-xs font-medium transition-colors " + (activeTab === "dataset" ? "bg-white text-slate-950 shadow-card" : "text-slate-600 hover:text-slate-950")}>数据集</button>
        <button type="button" role="tab" aria-selected={activeTab === "runs"} onClick={() => setActiveTab("runs")} className={"min-h-8 rounded-md px-3 text-xs font-medium transition-colors " + (activeTab === "runs" ? "bg-white text-slate-950 shadow-card" : "text-slate-600 hover:text-slate-950")}>运行记录</button>
      </div>

      {activeTab === "dataset" ? <section aria-label="评测数据集" className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-slate-950">测试问题集</h2>
            <p className="mt-1 text-sm text-slate-600">证据用“文档 + 原文摘录”标注，重建索引后仍然有效；只有片段 ID 的旧标注请补成原文锚点。</p>
          </div>
          {questions.length > 0 ? <Button type="button" size="sm" onClick={openCreateDrawer}>新建问题</Button> : null}
        </div>
        {loading ? <ListSkeleton /> : questions.length === 0 ? <EmptyState title="暂无评测问题" description="新建第一条问题后即可运行评测。" iconType="database" action={<Button type="button" onClick={openCreateDrawer}>新建问题</Button>} /> : <div className="app-scroller overflow-x-auto rounded-lg border border-slate-200 bg-white"><table className="min-w-[44rem] w-full text-left text-sm"><thead className="border-b border-slate-200 bg-slate-50/90 text-xs font-medium text-slate-600"><tr><th className="px-4 py-3">问题</th><th className="px-4 py-3">证据标注</th><th className="px-4 py-3">创建时间</th><th className="px-4 py-3 text-right">操作</th></tr></thead><tbody className="divide-y divide-slate-200">{questions.map((item) => <tr key={item.id} id={"question-" + item.id} className={requestedQuestion === item.id ? "bg-amber-50" : "hover:bg-slate-50/70"}><td className="min-w-0 max-w-[30rem] px-4 py-3 [overflow-wrap:anywhere]"><p className="font-medium text-slate-950">{item.question}</p>{item.expected_answer ? <Disclosure variant="inline" title="查看标准答案" className="mt-1.5"><p className="whitespace-pre-wrap text-xs text-slate-600">{item.expected_answer}</p></Disclosure> : null}</td><td className="px-4 py-3"><span className={"text-xs " + annotationToneClass[annotationSummary(item).tone]}>{annotationSummary(item).label}</span></td><td className="px-4 py-3 text-xs tabular-nums text-slate-600">{formatDate(item.created_at)}</td><td className="px-4 py-3 text-right"><div className="flex justify-end gap-2">{item.question_type !== "refusal" ? <Button variant="secondary" size="sm" onClick={() => openAnnotation(item)}>补标注</Button> : null}<Button variant="danger-ghost" size="sm" onClick={() => changeDeleteDialog(item)} loading={busyId === item.id}>删除</Button></div></td></tr>)}</tbody></table></div>}
      </section> : <section aria-label="评测运行记录" className="space-y-3">
        <div><h2 className="text-base font-semibold text-slate-950">评测运行记录</h2><p className="mt-1 text-sm text-slate-600">查看门禁、核心指标、成本与时间。</p></div>
        {loading ? <ListSkeleton /> : runs.length === 0 ? <EmptyState title="暂无运行记录" description="在上方选择参数后运行评测。" iconType="alert" /> : <div className="app-scroller overflow-x-auto rounded-lg border border-slate-200 bg-white"><table className="min-w-[54rem] w-full text-left text-sm"><thead className="border-b border-slate-200 bg-slate-50/90 text-xs font-medium text-slate-600"><tr><th className="px-4 py-3">时间</th><th className="px-4 py-3">门禁</th><th className="px-4 py-3 text-right">Hit@K</th><th className="px-4 py-3 text-right">Recall@K</th><th className="px-4 py-3 text-right">NDCG@K</th><th className="px-4 py-3 text-right">成本</th><th className="px-4 py-3 text-right">操作</th></tr></thead><tbody className="divide-y divide-slate-200">{runs.map((run) => <tr key={run.id} className="hover:bg-slate-50/70"><td className="px-4 py-3"><p className="text-slate-950">{formatDate(run.created_at)}</p><p className="mt-1 text-xs text-slate-600 [overflow-wrap:anywhere]">{run.suite_name}@{run.dataset_version}</p>{isPreviewRun(run) ? <p className="mt-1 text-xs font-medium text-amber-700">发布前评测</p> : null}{businessDateOf(run) ? <p className="mt-1 text-xs text-slate-600">适用期按 {businessDateOf(run)} 判断</p> : null}</td><td className="px-4 py-3"><span className={"inline-flex rounded-lg border px-2 py-1 text-xs font-medium " + gateClass(run)}>{gateLabel(run)}</span></td><td className="px-4 py-3 text-right font-mono text-slate-700">{formatMetric(run.hit_at_k)}</td><td className="px-4 py-3 text-right font-mono text-slate-700">{formatMetric(run.recall_at_k)}</td><td className="px-4 py-3 text-right font-mono text-slate-700">{formatMetric(run.ndcg_at_k)}</td><td className="px-4 py-3 text-right font-mono text-slate-700">{run.total_cost == null ? "-" : "$" + run.total_cost.toFixed(4)}</td><td className="px-4 py-3 text-right"><Button type="button" variant="secondary" size="sm" onClick={() => setSelectedRun(run)}>详情</Button></td></tr>)}</tbody></table></div>}
      </section>}

      <Drawer open={questionDrawerOpen} title="新建评测问题" onClose={() => { if (!saving) closeQuestionDrawer(); }}>
        <form onSubmit={handleCreate} className="space-y-4 p-4">
          <Textarea label="测试问题" value={question} onChange={(event) => setQuestion(event.target.value)} placeholder="例如：公司的财务报销周期是多久？" required rows={3} disabled={saving} />
          <AnchorEditor documents={documents} anchors={createAnchors} onChange={setCreateAnchors} disabled={saving} />
          <Textarea label="标准期望答案" value={expectedAnswer} onChange={(event) => setExpectedAnswer(event.target.value)} placeholder="可选" rows={4} disabled={saving} />
          {dialogError ? <Alert variant="error" className="[overflow-wrap:anywhere]">{dialogError}</Alert> : null}
          <Button type="submit" className="w-full" loading={saving} disabled={!kbId || !question.trim()}>保存问题</Button>
        </form>
      </Drawer>

      <Drawer open={Boolean(annotating)} title="补充证据标注" onClose={() => { if (!saving) closeAnnotationDrawer(); }}>
        {annotating ? <form onSubmit={handleAnnotate} className="space-y-4 p-4">
          <p className="text-sm font-medium text-slate-950 [overflow-wrap:anywhere]">{annotating.question}</p>
          {(annotating.expected_chunk_ids ?? []).length > 0 && documentAnchors(annotating).length === 0 ? <Alert variant="warning">这道题现在按 {(annotating.expected_chunk_ids ?? []).length} 个片段 ID 计分，重建索引后会失效。保存原文锚点后，片段 ID 会被清除。</Alert> : null}
          <AnchorEditor documents={documents} anchors={annotationAnchors} onChange={setAnnotationAnchors} disabled={saving} />
          <Textarea label="标准期望答案" value={annotationAnswer} onChange={(event) => setAnnotationAnswer(event.target.value)} placeholder="可选" rows={4} disabled={saving} />
          {dialogError ? <Alert variant="error" className="[overflow-wrap:anywhere]">{dialogError}</Alert> : null}
          <Button type="submit" className="w-full" loading={saving}>保存标注</Button>
        </form> : null}
      </Drawer>

      <Drawer open={Boolean(selectedRun)} title="评测运行详情" onClose={() => setSelectedRun(null)} className="max-w-[42rem]">
        {selectedRun ? <div className="min-w-0 space-y-5 p-4 [overflow-wrap:anywhere] sm:p-5">
          <div className="border-b border-slate-200 pb-4"><div className="flex flex-wrap items-center gap-2"><p className="text-sm font-semibold text-slate-950">{formatDate(selectedRun.created_at)}</p><span className={"inline-flex rounded-lg border px-2 py-1 text-xs font-medium " + gateClass(selectedRun)}>{gateLabel(selectedRun)}</span></div><p className="mt-2 text-xs text-slate-600">{selectedRun.suite_name}@{selectedRun.dataset_version}</p>{businessDateOf(selectedRun) ? <p className="mt-1 text-xs text-slate-600">文档适用期按 {businessDateOf(selectedRun)} 判断；与另一次运行比较时，请用同一判断日重跑。</p> : null}{selectedRun.failure_reason ? <p className="mt-2 text-xs text-red-700">{selectedRun.failure_reason}</p> : null}{isPreviewRun(selectedRun) ? <p className="mt-2 text-xs text-amber-700">发布前评测：待发布版本替换了当前版本，这次运行不作为以后运行的比较基线。</p> : null}{scoringCoverageOf(selectedRun) ? <p className="mt-2 text-xs text-slate-600">{scoringCoverageText(scoringCoverageOf(selectedRun)!)}。无法计分和待补标注的题不计入召回指标。</p> : null}</div>
          <MetricGrid items={selectedRunMetrics} columns={3} />
          {selectedRun.comparison?.baseline_available ? <section><h3 className="text-sm font-semibold text-slate-950">相对基线</h3>{selectedRun.comparison.knowledge_changed ? <p className="mt-1 text-xs text-amber-700">对比的那次运行用的是另一组文档版本，下面的差异反映知识变化，不按质量回归处理。</p> : null}<dl className="mt-2 grid grid-cols-2 gap-x-4 gap-y-2 text-xs text-slate-700"><div><dt className="text-slate-500">Recall@K</dt><dd>{formatDelta(selectedRun.comparison.deltas.recall_at_k)}</dd></div><div><dt className="text-slate-500">回答正确性</dt><dd>{formatDelta(selectedRun.comparison.deltas.answer_correctness)}</dd></div><div><dt className="text-slate-500">引用准确率</dt><dd>{formatDelta(selectedRun.comparison.deltas.citation_accuracy)}</dd></div><div><dt className="text-slate-500">成本</dt><dd>{formatDelta(selectedRun.comparison.deltas.total_cost)}</dd></div><div><dt className="text-slate-500">P95</dt><dd>{formatDelta(selectedRun.comparison.deltas.p95_latency_ms)}</dd></div></dl></section> : null}
          {selectedRun.gate?.failures?.length ? <section><h3 className="text-sm font-semibold text-slate-950">门禁失败项</h3><ul className="mt-2 space-y-2 text-xs text-red-700">{selectedRun.gate.failures.map((failure) => <li key={failure.metric}>{failure.metric}：{failure.reason}</li>)}</ul></section> : null}
        </div> : null}
      </Drawer>

      <ConfirmDialog open={Boolean(pendingDelete)} title="删除评测问题" description="该问题将从当前评测集永久删除，已有评测运行结果不会改变。" confirmLabel="确认删除问题" busy={Boolean(busyId)} error={pendingDelete ? dialogError : ""} onConfirm={() => { if (pendingDelete) void handleDelete(pendingDelete.id); }} onClose={() => changeDeleteDialog(null)} />
      </div>
    </main>
  );
}

export default function EvalPage() {
  return (
    <Suspense fallback={<main className="app-page"><ListSkeleton /></main>}>
      <EvalPageContent />
    </Suspense>
  );
}
