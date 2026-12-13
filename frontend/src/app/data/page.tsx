"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { useAppSession } from "@/components/app-session-provider";
import { PageHeader } from "@/components/ui/page-header";
import { SectionTabs } from "@/components/ui/section-tabs";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/input";
import { EmptyState } from "@/components/ui/empty-state";
import { StatusBadge } from "@/components/ui/status-badge";
import { ListSkeleton } from "@/components/ui/skeleton";
import { listKnowledgeBases } from "@/lib/api/domains/knowledge-bases";
import { cancelJob, retryJob } from "@/lib/api/domains/documents";
import {
  collectOnlineSamples,
  createSnapshot,
  getDataOverview,
  getDataSupply,
  listAssets,
  listDataJobs,
  listSnapshots,
  repairSupplyDraft,
  type AssetFacet,
  type DataAsset,
  type DataJob,
  type DataOverview,
  type DataSupplySummary,
  type KnowledgeSnapshot,
} from "@/lib/api/domains/data-platform";
import { exportDatasetVersion } from "@/lib/api/domains/evaluation-platform";
import { ApiError } from "@/lib/api/transport";
import { statusLabel, publishStatusLabel } from "@/lib/status-labels";
import { applicabilityLabel, applicabilityLapsed } from "@/features/workbench/evidence";
import type { KnowledgeBase } from "@/lib/api/types";

const PAGE_SIZE = 30;
const JOB_POLL_MS = 5000;
const tabs = [
  { id: "assets", label: "知识资产" },
  { id: "governance", label: "治理待办" },
  { id: "jobs", label: "摄入任务" },
  { id: "snapshots", label: "知识快照" },
  { id: "supply", label: "数据供给" },
];
const supplyRoleLabels: Record<string, string> = {
  core: "核心集合",
  online: "现网回流",
  development: "开发调优",
};
const preflightReasonLabels: Record<string, string> = {
  revoked_sources_in_draft: "草稿包含已撤权或失效来源，需先清理",
  total_below_100: "有效独立样本不足 100 条",
  rag_below_20: "RAG 有效样本不足 20 条",
  agent_below_20: "Agent 有效样本不足 20 条",
  development_leakage: "存在与已启动开发历史重复/近重复的泄漏样本",
  core_overlap: "存在与已发布核心集重叠的样本",
};

function downloadSupplyJson(value: unknown, filename: string) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], { type: "application/json" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}
const quality: Record<string, string> = {
  passed: "质量通过",
  degraded: "质量降级",
  failed: "质量未通过",
  unassessed: "尚未评估",
  pending: "等待评估",
};
const reasons: Record<string, string> = {
  "quality_status:degraded": "质量降级，待复核",
  "quality_status:failed": "质量检查未通过",
  "review_status:pending": "等待人工复核",
  "publish_status:pending": "等待验收发布",
  "index_status:failed": "索引失败",
  duplicate: "重复文档",
  ingestion_failed: "摄入失败",
  possible_conflict: "可能存在制度冲突",
};

function formatPercent(ratio: number | null): string {
  if (ratio === null || !Number.isFinite(ratio)) return "—";
  return `${Math.round(ratio * 100)}%`;
}

export default function DataPage() {
  const session = useAppSession();
  const { token, currentWorkspaceId } = session;
  const [kbs, setKbs] = useState<KnowledgeBase[]>([]);
  const [kb, setKb] = useState("");
  const [input, setInput] = useState("");
  const [query, setQuery] = useState("");
  const [tab, setTab] = useState("assets");
  const [page, setPage] = useState(0);
  const [assets, setAssets] = useState<DataAsset[]>([]);
  const [jobs, setJobs] = useState<DataJob[]>([]);
  const [snapshots, setSnapshots] = useState<KnowledgeSnapshot[]>([]);
  const [supply, setSupply] = useState<DataSupplySummary | null>(null);
  const [supplyDenied, setSupplyDenied] = useState(false);
  const [supplyMessage, setSupplyMessage] = useState("");
  const overviewKey = JSON.stringify([currentWorkspaceId, kb, session.user?.id]);
  const [overviewResult, setOverview] = useState<{ key: string; data?: DataOverview; error?: boolean; time?: string } | null>(null);
  const overviewState = overviewResult?.key === overviewKey ? overviewResult : null;
  const overview = overviewState?.data;
  const [assetFacet, setAssetFacet] = useState<AssetFacet>("all");
  const [name, setName] = useState("");
  const [snapshotDate, setSnapshotDate] = useState("");
  const [error, setError] = useState("");
  const [actionError, setActionError] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  const refreshOverview = useRef<(() => void) | null>(null);

  const generation = useRef(0);
  const overviewGen = useRef(0);
  const scope = `${currentWorkspaceId}:${kb}:${query}:${tab}:${page}:${assetFacet}`;
  const scopeRef = useRef(scope);
  scopeRef.current = scope;

  const isAdmin = session.user?.role === "admin" && !session.user?.is_demo;
  const canSnapshot = isAdmin || kbs.find((k) => k.id === kb)?.current_user_permission === "owner";
  const permission = (id: string) => kbs.find((k) => k.id === id)?.current_user_permission;
  const canWrite = (id: string) => isAdmin || ["write", "owner"].includes(permission(id) ?? "");
  const canOwn = (id: string) => isAdmin || permission(id) === "owner";

  useEffect(() => {
    const timer = setTimeout(() => {
      setQuery(input.trim());
      setPage(0);
    }, 300);
    return () => clearTimeout(timer);
  }, [input]);

  useEffect(() => {
    setKb("");
    setPage(0);
    setKbs([]);
    setAssets([]);
    setJobs([]);
    setSnapshots([]);
    setSupply(null);
    setSupplyDenied(false);
    setOverview(null);
    if (!token || !currentWorkspaceId || session.user?.is_demo) return;
    const c = new AbortController();
    listKnowledgeBases(token, { workspaceId: currentWorkspaceId }, c.signal)
      .then((rows) => {
        if (!c.signal.aborted) setKbs(rows);
      })
      .catch((e) => {
        if (!c.signal.aborted) setError(e instanceof Error ? e.message : "知识库加载失败");
      });
    return () => c.abort();
  }, [token, currentWorkspaceId, session.user?.is_demo]);

  // Daily operations overview for the current workspace / KB scope.
  useEffect(() => {
    if (!token || !currentWorkspaceId || session.user?.is_demo) {
      setOverview(null);
      return;
    }
    const req = ++overviewGen.current;
    const c = new AbortController();
    const params = new URLSearchParams({ workspace_id: currentWorkspaceId });
    if (kb) params.set("knowledge_base_id", kb);
    setOverview(old => old?.key === overviewKey ? old : null);
    // Coalesce background refreshes instead of aborting a slow overview on every jobs poll.
    let pending = false;
    let queued = false;
    const current = () => !c.signal.aborted && req === overviewGen.current;
    const refresh = async () => {
      if (pending) {
        queued = true;
        return;
      }
      pending = true;
      try {
        const data = await getDataOverview(token, params.toString(), c.signal);
        if (current()) setOverview({ key: overviewKey, data, time: new Date().toLocaleTimeString() });
      } catch {
        if (current()) {
          setOverview(old => ({ ...(old?.key === overviewKey ? old : {}), key: overviewKey, error: true }));
        }
      } finally {
        pending = false;
        if (queued && current()) {
          queued = false;
          void refresh();
        }
      }
    };
    refreshOverview.current = refresh;
    void refresh();
    return () => {
      refreshOverview.current = null;
      c.abort();
    };
  }, [token, currentWorkspaceId, kb, overviewKey, revision, session.user?.is_demo]);

  useEffect(() => {
    const request = ++generation.current;
    const c = new AbortController();
    const current = () => !c.signal.aborted && request === generation.current;
    let timer: ReturnType<typeof setTimeout> | undefined;

    // A new scope, manual refresh or completed action always starts a visible request.
    setLoading(true);
    setError("");
    setActionError("");
    setAssets([]);
    setJobs([]);
    setSnapshots([]);
    setSupply(null);
    setSupplyDenied(false);
    if (!token || !currentWorkspaceId || session.user?.is_demo || (["snapshots", "supply"].includes(tab) && (!kb || !canSnapshot))) {
      setLoading(false);
      return () => c.abort();
    }
    const params = new URLSearchParams({
      workspace_id: currentWorkspaceId,
      limit: String(PAGE_SIZE),
      offset: String(page * PAGE_SIZE),
    });
    if (kb) params.set("knowledge_base_id", kb);
    if (query) params.set("q", query);
    if (tab === "governance") params.set("governance_only", "true");
    if (["assets", "governance"].includes(tab) && assetFacet !== "all") {
      params.set("facet", assetFacet);
    }

    async function load(silent = false) {
      // Retry transient poll failures while keeping the last known active rows visible.
      let pollAgain = silent;
      try {
        if (tab === "snapshots") {
          const rows = await listSnapshots(token!, kb, c.signal);
          if (current()) setSnapshots(rows);
        } else if (tab === "supply") {
          try {
            const data = await getDataSupply(token!, kb, c.signal);
            if (current()) {
              setSupply(data);
              setSupplyDenied(false);
            }
          } catch (err) {
            if (err instanceof ApiError && err.status === 403) {
              if (current()) setSupplyDenied(true);
            } else {
              throw err;
            }
          }
        } else if (tab === "jobs") {
          const rows = await listDataJobs(token!, params.toString(), c.signal);
          if (current()) {
            setJobs(rows);
            pollAgain = rows.some((j) =>
              (j.retryable && j.failure_kind !== "enqueue_failed") ||
              ["pending", "running", "cancel_requested"].includes(j.status),
            );
          }
        } else {
          const rows = await listAssets(token!, params.toString(), c.signal);
          if (current()) setAssets(rows);
        }
      } catch (e) {
        if (current() && !silent) setError(e instanceof Error ? e.message : "加载失败，请重试。");
      } finally {
        if (current()) {
          if (silent) refreshOverview.current?.();
          else setLoading(false);
          if (pollAgain) timer = setTimeout(() => void load(true), JOB_POLL_MS);
        }
      }
    }
    void load();
    return () => {
      clearTimeout(timer);
      c.abort();
    };
  }, [token, currentWorkspaceId, kb, query, tab, page, assetFacet, revision, canSnapshot, session.user?.is_demo]);

  async function action(fn: () => Promise<unknown>) {
    const origin = scopeRef.current;
    setBusy(true);
    setActionError("");
    setSupplyMessage("");
    try {
      await fn();
      if (origin === scopeRef.current) setRevision((v) => v + 1);
    } catch (e) {
      if (origin === scopeRef.current) setActionError(e instanceof Error ? e.message : "操作失败，请重试。");
    } finally {
      setBusy(false);
    }
  }

  const count = tab === "jobs" ? jobs.length : assets.length;

  if (session.user?.is_demo) {
    return (
      <main className="app-page">
        <PageHeader title="数据中台" />
        <Alert>演示会话不开放数据管理。</Alert>
      </main>
    );
  }

  const qualityTotal = overview
    ? overview.quality.passed + overview.quality.degraded + overview.quality.failed + overview.quality.unassessed
    : 0;
  const activeJobsCount = overview ? overview.jobs_24h.running + overview.jobs_24h.pending : 0;
  const lapsedDocsCount = overview
    ? overview.applicability.expired + overview.applicability.not_yet_effective + overview.applicability.superseded
    : 0;

  return (
    <main className="app-page space-y-5">
      <PageHeader
        title="数据中台"
        description="企业知识资产健康巡检、治理待办、不可变知识快照与线上脱敏样本双下游供给闭环。"
        actions={
          <div className="flex flex-wrap items-center gap-2">
            {isAdmin ? (
              <Link
                href="/admin/observability"
                className="inline-flex min-h-9 items-center rounded-lg border border-slate-300 bg-white px-3 text-sm font-medium text-slate-700 transition-colors hover:bg-slate-50 hover:text-slate-950"
              >
                运维观测台 →
              </Link>
            ) : null}
            <Button variant="secondary" disabled={loading} onClick={() => setRevision((v) => v + 1)}>
              刷新
            </Button>
          </div>
        }
      />

      {overviewState?.error ? (
        <Alert variant="error">概览加载失败{overview && `，当前显示 ${overviewState.time} 的数据`}。
          <button type="button" className="underline" onClick={() => setRevision(v => v + 1)}>重试概览</button>
        </Alert>
      ) : !overview && currentWorkspaceId ? <div aria-label="正在加载概览" className="h-24 animate-pulse rounded-lg bg-slate-100" /> : null}
      {overview ? (
        <section aria-label="日常运维健康总览" className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <button
              type="button"
              onClick={() => {
                setTab("assets");
                setAssetFacet("all");
                setPage(0);
              }}
              className={`rounded-lg border bg-white p-4 text-left transition-colors hover:border-slate-300 ${
                tab === "assets" && assetFacet === "all" ? "border-brand-300 ring-1 ring-brand-500/20" : "border-slate-200"
              }`}
            >
              <p className="text-xs font-medium text-slate-500">知识资产</p>
              <div className="mt-1.5 flex items-baseline gap-2">
                <span className="font-mono text-2xl font-semibold tabular-nums text-slate-950">
                  {overview.assets.total}
                </span>
                <span className="text-xs text-emerald-700">
                  已服务 {overview.assets.indexed}
                </span>
              </div>
              <p className="mt-1.5 text-xs text-slate-500">
                有反馈 {overview.assets.with_feedback} · 有评测 {overview.assets.with_eval}
              </p>
            </button>

            <div className="rounded-lg border border-slate-200 bg-white p-4">
              <button type="button" className="block w-full text-left" onClick={() => {
                setInput(""); setQuery(""); setTab("governance"); setAssetFacet("all"); setPage(0);
              }}>
                <span className="block text-xs font-medium text-slate-500">治理待办</span>
                <span className="mr-2 font-mono text-2xl font-semibold">{overview.assets.governance_todo}</span>
                <span className="text-xs text-slate-600">{overview.assets.governance_todo > 0 ? "需复核或修复" : "全部健康"}</span>
              </button>
              <p className="mt-1.5 text-xs text-slate-500">
                <button type="button" className="text-brand-700 hover:underline" onClick={() => {
                  setInput(""); setQuery(""); setTab("assets"); setAssetFacet("publication"); setPage(0);
                }}>待发布版本 {overview.assets.candidate_pending}</button> · 冲突 {overview.applicability.conflicts}
              </p>
            </div>

            <button
              type="button"
              onClick={() => {
                setTab("jobs");
                setPage(0);
              }}
              className={`rounded-lg border bg-white p-4 text-left transition-colors hover:border-slate-300 ${
                tab === "jobs" ? "border-brand-300 ring-1 ring-brand-500/20" : "border-slate-200"
              }`}
            >
              <p className="text-xs font-medium text-slate-500">近 24h 摄入流水线</p>
              <div className="mt-1.5 flex items-baseline gap-2">
                <span className="font-mono text-2xl font-semibold tabular-nums text-slate-950">
                  {formatPercent(overview.jobs_24h.success_rate)}
                </span>
                <span className="text-xs text-slate-500">
                  共 {overview.jobs_24h.total} 次
                </span>
              </div>
              <p className="mt-1.5 text-xs text-slate-500">
                进行中 {activeJobsCount} ·{" "}
                <span className={overview.jobs_24h.failed > 0 ? "font-medium text-red-700" : ""}>
                  失败 {overview.jobs_24h.failed}
                </span>
              </p>
            </button>

            <button
              type="button"
              onClick={() => {
                if (overview.snapshots) {
                  setTab("snapshots");
                  setPage(0);
                } else {
                  setTab("assets");
                  setInput("");
                  setQuery("");
                  setAssetFacet("non_applicable");
                  setPage(0);
                }
              }}
              className={`rounded-lg border bg-white p-4 text-left transition-colors hover:border-slate-300 ${
                (overview.snapshots ? tab === "snapshots" : tab === "assets" && assetFacet === "non_applicable")
                  ? "border-brand-300 ring-1 ring-brand-500/20" : "border-slate-200"
              }`}
            >
              {overview.snapshots ? (
                <>
                  <p className="text-xs font-medium text-slate-500">知识快照健康</p>
                  <div className="mt-1.5 flex items-baseline gap-2">
                    <span className="font-mono text-2xl font-semibold tabular-nums text-slate-950">
                      {overview.snapshots.available}
                    </span>
                    <span className="text-xs text-slate-500">/ {overview.snapshots.total} 可用</span>
                  </div>
                  <p className="mt-1.5 text-xs text-slate-500">
                    {overview.snapshots.unavailable > 0 ? (
                      <span className="font-medium text-amber-800">
                        {overview.snapshots.unavailable} 个来源已失效
                      </span>
                    ) : (
                      "全部快照来源完整"
                    )}
                  </p>
                </>
              ) : (
                <>
                  <p className="text-xs font-medium text-slate-500">适用期与失效提醒</p>
                  <div className="mt-1.5 flex items-baseline gap-2">
                    <span
                      className={`font-mono text-2xl font-semibold tabular-nums ${
                        lapsedDocsCount > 0 ? "text-amber-700" : "text-slate-950"
                      }`}
                    >
                      {lapsedDocsCount}
                    </span>
                    <span className="text-xs text-slate-500">篇非现行</span>
                  </div>
                  <p className="mt-1.5 text-xs text-slate-500">
                    过期 {overview.applicability.expired} · 未生效 {overview.applicability.not_yet_effective} · 被替代{" "}
                    {overview.applicability.superseded}
                  </p>
                </>
              )}
            </button>
          </div>

          {qualityTotal > 0 ? (
            <div className="rounded-lg border border-slate-200 bg-white px-4 py-3">
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                <span className="font-medium text-slate-700">质量分布</span>
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-slate-600">
                  <span className="inline-flex items-center gap-1.5">
                    <span className="h-2 w-2 rounded-full bg-emerald-500" />
                    通过 {overview.quality.passed}
                  </span>
                  <span className="inline-flex items-center gap-1.5">
                    <span className="h-2 w-2 rounded-full bg-amber-400" />
                    降级 {overview.quality.degraded}
                  </span>
                  <span className="inline-flex items-center gap-1.5">
                    <span className="h-2 w-2 rounded-full bg-red-500" />
                    未通过 {overview.quality.failed}
                  </span>
                  <span className="inline-flex items-center gap-1.5">
                    <span className="h-2 w-2 rounded-full bg-slate-300" />
                    未评估 {overview.quality.unassessed}
                  </span>
                </div>
              </div>
              <div className="mt-2 flex h-2 w-full overflow-hidden rounded-full bg-slate-100" aria-hidden="true">
                {overview.quality.passed > 0 ? (
                  <div
                    className="bg-emerald-500 transition-all"
                    style={{ width: `${(overview.quality.passed / qualityTotal) * 100}%` }}
                  />
                ) : null}
                {overview.quality.degraded > 0 ? (
                  <div
                    className="bg-amber-400 transition-all"
                    style={{ width: `${(overview.quality.degraded / qualityTotal) * 100}%` }}
                  />
                ) : null}
                {overview.quality.failed > 0 ? (
                  <div
                    className="bg-red-500 transition-all"
                    style={{ width: `${(overview.quality.failed / qualityTotal) * 100}%` }}
                  />
                ) : null}
                {overview.quality.unassessed > 0 ? (
                  <div
                    className="bg-slate-300 transition-all"
                    style={{ width: `${(overview.quality.unassessed / qualityTotal) * 100}%` }}
                  />
                ) : null}
              </div>
            </div>
          ) : null}
        </section>
      ) : null}

      <div className="flex flex-wrap items-end justify-between gap-3 rounded-lg border border-slate-200 bg-white p-4">
        <div className="flex flex-1 flex-wrap items-end gap-3">
          <Select
            label="知识库"
            containerClassName="w-full sm:w-72"
            value={kb}
            onChange={(e) => {
              setKb(e.target.value);
              setPage(0);
              setName("");
              setSnapshotDate("");
            }}
          >
            <option value="">当前工作区全部知识库</option>
            {kbs.map((k) => (
              <option key={k.id} value={k.id}>
                {k.name}
              </option>
            ))}
          </Select>
          {["assets", "governance"].includes(tab) && (
            <Input
              label="搜索文档"
              type="search"
              containerClassName="w-full sm:w-64"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="按文件名搜索"
            />
          )}
        </div>
        {["assets", "governance"].includes(tab) && (
          <div className="flex flex-wrap items-center gap-1.5 text-xs" role="group" aria-label="资产快捷筛选">
            {(
              [
                ["all", "全部"],
                ["feedback", "有反馈"],
                ["eval", "有评测样本"],
                ["candidate", "待处理"],
                ["publication", "待发布"],
                ["non_applicable", "非现行"],
              ] as const
            ).map(([id, label]) => (
              <button
                key={id}
                type="button"
                aria-pressed={assetFacet === id}
                onClick={() => {
                  setAssetFacet(id);
                  setPage(0);
                }}
                className={`min-h-8 rounded-lg border px-2.5 font-medium transition-colors ${
                  assetFacet === id
                    ? "border-brand-600 bg-brand-50 text-brand-700"
                    : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        )}
      </div>

      <SectionTabs
        items={tabs}
        value={tab}
        onChange={(v) => {
          setTab(v);
          setPage(0);
          setAssetFacet("all");
          setSupplyMessage("");
        }}
        label="数据管理"
      />

      {error && <Alert variant="error">{error}</Alert>}
      {actionError && <Alert variant="error">{actionError}</Alert>}
      {supplyMessage && tab === "supply" && <Alert variant="success">{supplyMessage}</Alert>}

      {loading ? (
        <div role="status" aria-label="正在加载数据">
          <ListSkeleton />
        </div>
      ) : (
        !error && (
          <>
            {["assets", "governance"].includes(tab) &&
              (assets.length === 0 ? (
                <EmptyState
                  title={
                    assetFacet !== "all"
                      ? "当前快捷筛选下没有匹配文档"
                      : tab === "governance"
                        ? "当前没有治理待办"
                        : "没有匹配的文档"
                  }
                  description={
                    assetFacet !== "all"
                      ? "切换到“全部”查看该范围下的所有文档资产。"
                      : page > 0
                        ? "本页没有更多记录，请返回上一页。"
                        : "调整知识库或搜索条件，或先在知识库中上传文档。"
                  }
                  iconType={assetFacet !== "all" ? "search" : "database"}
                  action={
                    assetFacet !== "all" ? (
                      <Button
                        size="sm"
                        variant="secondary"
                        onClick={() => {
                          setAssetFacet("all");
                          setPage(0);
                        }}
                      >
                        查看全部
                      </Button>
                    ) : (
                      <Link href="/kb" className="text-sm text-brand-700">
                        前往知识库
                      </Link>
                    )
                  }
                />
              ) : (
                <div className="divide-y divide-slate-200 rounded-lg border border-slate-200 bg-white">
                  {assets.map((a) => {
                    const appStatus = a.applicability?.status;
                    const showApplicability = Boolean(appStatus && appStatus !== "unspecified");
                    const lapsed = applicabilityLapsed(a.applicability as Parameters<typeof applicabilityLapsed>[0]);
                    return (
                      <article
                        key={a.id}
                        className="flex min-w-0 flex-col justify-between gap-3 p-4 transition-colors hover:bg-slate-50/70 sm:flex-row sm:items-start sm:p-5"
                      >
                        <div className="min-w-0 space-y-2">
                          <Link
                            className="block font-medium text-brand-700 hover:underline [overflow-wrap:anywhere]"
                            href={`/kb/${a.knowledge_base_id}/documents?document=${a.id}${a.pending_versions?.length ? "&panel=versions" : ""}`}
                          >
                            {a.filename}
                          </Link>
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="min-w-0 text-xs text-slate-500 [overflow-wrap:anywhere]">
                              {a.kb_name} · {a.version_no == null ? "尚无服务版本" : `现行 v${a.version_no}`}
                            </span>
                            <StatusBadge status={a.status}>{statusLabel(a.status)}</StatusBadge>
                            {showApplicability && appStatus ? (
                              <StatusBadge variant={lapsed ? "warning" : "neutral"} dot={false}>
                                {applicabilityLabel(appStatus as Parameters<typeof applicabilityLabel>[0])}
                              </StatusBadge>
                            ) : null}
                            {a.version_no != null && (
                              <span className="text-xs text-slate-600">
                                {quality[a.quality_status ?? ""] ?? "尚未评估"} ·{" "}
                                {publishStatusLabel(a.publish_status ?? "not_required")}
                              </span>
                            )}
                          </div>
                          {!!a.pending_versions?.length && <p className="text-sm text-amber-800">
                            待发布 {a.pending_versions.map(n => `v${n}`).join("、")}
                          </p>}
                          {a.candidate_version_no != null && !a.pending_versions?.includes(a.candidate_version_no) && (
                            <p className="text-sm text-amber-800">
                              {"pending" === a.candidate_status?.publish ? "待处理" : "最新版本"} v{a.candidate_version_no} ·{" "}
                              {quality[a.candidate_status?.quality ?? ""] ?? "尚未评估"} ·{" "}
                              {publishStatusLabel(a.candidate_status?.publish ?? "pending")}
                            </p>
                          )}
                          <p className="text-xs text-slate-500">
                            关联反馈 {a.feedback_count} · 评测样本 {a.eval_case_count}
                          </p>
                          {a.governance_reasons.length > 0 && (
                            <p className="text-sm text-amber-800">
                              {a.governance_reasons.map((r) => reasons[r] ?? "需要人工检查").join("；")}
                            </p>
                          )}
                        </div>
                        <div className="flex shrink-0 gap-3 text-sm">
                          <Link
                            className="text-brand-700 hover:underline"
                            href={`/kb/${a.knowledge_base_id}/documents?document=${a.id}${a.pending_versions?.length ? "&panel=versions" : ""}`}
                          >
                            {a.pending_versions?.length ? "查看待发布版本" : "查看文档"}
                          </Link>
                          <Link
                            className="text-brand-700 hover:underline"
                            href={`/eval?kb=${a.knowledge_base_id}&mode=platform`}
                          >
                            查看评测
                          </Link>
                        </div>
                      </article>
                    );
                  })}
                </div>
              ))}

            {tab === "jobs" &&
              (jobs.length === 0 ? (
                <EmptyState title="没有摄入任务" description="上传文档后，解析与索引任务会出现在这里。" />
              ) : (
                <div className="divide-y divide-slate-200 rounded-lg border border-slate-200 bg-white">
                  {jobs.map((j) => (
                    <article key={j.id} className="flex min-w-0 flex-col justify-between gap-3 p-4 sm:flex-row sm:p-5">
                      <div className="min-w-0 space-y-2">
                        <p className="font-medium [overflow-wrap:anywhere]">{j.filename || j.kb_name}</p>
                        <div className="flex min-w-0 flex-wrap items-center gap-2">
                          <StatusBadge status={j.status}>{statusLabel(j.status)}</StatusBadge>
                          <span className="min-w-0 text-xs text-slate-500 [overflow-wrap:anywhere]">
                            {j.kb_name} · {j.progress}%
                          </span>
                        </div>
                        {(j.retryable && j.failure_kind !== "enqueue_failed") && <p className="text-xs text-amber-800">等待自动重试</p>}
                        {j.error && (
                          <p className="max-w-xl text-sm text-red-700 [overflow-wrap:anywhere]">{j.error}</p>
                        )}
                      </div>
                      <div className="flex items-start gap-2">
                        {canWrite(j.kb_id) && ["pending", "running"].includes(j.status) && (
                          <Button
                            size="sm"
                            variant="secondary"
                            disabled={busy}
                            onClick={() => void action(() => cancelJob(token!, j.id))}
                          >
                            取消任务
                          </Button>
                        )}
                        {canOwn(j.kb_id) && j.manual_retry_allowed && j.document_id && (
                          <Button
                            size="sm"
                            variant="secondary"
                            disabled={busy}
                            onClick={() => void action(() => retryJob(token!, j.id))}
                          >
                            重试原版本
                          </Button>
                        )}
                        <Link href={`/kb/${j.kb_id}/jobs`} className="px-2 py-2 text-sm text-brand-700 hover:underline">
                          任务详情
                        </Link>
                      </div>
                    </article>
                  ))}
                </div>
              ))}

            {tab === "snapshots" &&
              (!kb ? (
                <EmptyState
                  title="选择知识库查看快照"
                  description="快照固定一个知识库在业务日的完整文档版本集合。"
                />
              ) : !canSnapshot ? (
                <Alert>
                  只有该知识库的所有者和平台管理员可以创建、查看历史知识快照。您仍可浏览知识资产与摄入记录。
                </Alert>
              ) : (
                <section className="space-y-4">
                  <form
                    className="flex flex-col gap-3 rounded-lg border border-slate-200 bg-white p-4 sm:flex-row sm:items-end sm:p-5"
                    onSubmit={(e) => {
                      e.preventDefault();
                      void action(async () => {
                        await createSnapshot(token!, kb, name.trim(), snapshotDate || undefined);
                        if (scope === scopeRef.current) {
                          setName("");
                          setSnapshotDate("");
                        }
                      });
                    }}
                  >
                    <Input
                      label="快照名称"
                      required
                      maxLength={200}
                      value={name}
                      onChange={(e) => setName(e.target.value)}
                      helperText="固定指定业务日已发布且有效的文档版本。"
                    />
                    <Input
                      label="业务日期（可选）"
                      type="date"
                      containerClassName="w-full sm:w-48"
                      value={snapshotDate}
                      onChange={(e) => setSnapshotDate(e.target.value)}
                      helperText="留空默认今天"
                    />
                    <Button type="submit" loading={busy} disabled={!name.trim()}>
                      创建知识快照
                    </Button>
                  </form>
                  {snapshots.length === 0 ? (
                    <EmptyState
                      title="尚未创建知识快照"
                      description="创建后可在评测中绑定固定的知识输入。"
                    />
                  ) : (
                    <div className="divide-y divide-slate-200 rounded-lg border border-slate-200 bg-white">
                      {snapshots.map((s) => (
                        <article
                          key={s.id}
                          className="flex min-w-0 flex-col justify-between gap-3 p-4 sm:flex-row sm:p-5"
                        >
                          <div className="min-w-0 space-y-2">
                            <p className="font-medium [overflow-wrap:anywhere]">{s.name}</p>
                            <div className="flex flex-wrap items-center gap-2">
                              <span className="text-xs text-slate-500">
                                {s.business_date} · {s.manifest.versions?.length ?? 0} 个文档版本
                              </span>
                              <StatusBadge variant={s.status === "available" ? "neutral" : "warning"}>
                                {s.status === "available" ? "来源完整" : "来源不可用"}
                              </StatusBadge>
                            </div>
                            {s.status !== "available" && s.unavailable_reason ? (
                              <p className="text-xs text-amber-800">失效原因：{s.unavailable_reason}</p>
                            ) : null}
                            <details className="text-xs text-slate-500">
                              <summary className="cursor-pointer">版本标识</summary>
                              <p className="mt-2 break-all font-mono">{s.content_hash}</p>
                            </details>
                          </div>
                          <Link
                            href={`/eval?kb=${kb}&mode=platform&tab=runs&snapshot=${encodeURIComponent(s.id)}`}
                            className="shrink-0 text-sm text-brand-700 hover:underline"
                          >
                            用于评测 →
                          </Link>
                        </article>
                      ))}
                    </div>
                  )}
                  <p className="text-xs text-slate-500">
                    最多显示最近 200 个快照；提交评测时还会校验索引与模型身份。
                  </p>
                </section>
              ))}

            {tab === "supply" &&
              (!kb ? (
                <EmptyState
                  title="选择知识库查看数据供给"
                  description="数据供给汇总单个知识库向下游检索快照与离线评测题集版本的供给血缘、配额与防泄漏预检。"
                />
              ) : !canSnapshot || supplyDenied ? (
                <Alert>
                  派生线上样本与数据供给受工作区运营权限保护，仅对知识库所有者兼工作区管理员（或平台管理员）开放；普通成员不会接触线上脱敏样本池。
                </Alert>
              ) : !supply ? (
                <EmptyState title="暂无供给数据" description="当前知识库尚未生成供给记录。" />
              ) : (
                <section aria-label="双下游数据供给闭环" className="space-y-5">
                  <div className="grid gap-4 lg:grid-cols-2">
                    <section className="space-y-3 rounded-lg border border-slate-200 bg-white p-5">
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div>
                          <p className="text-xs font-medium text-brand-700">下游一 · 知识检索语料供给</p>
                          <h2 className="mt-0.5 text-base font-semibold text-slate-950">冻结知识快照</h2>
                        </div>
                        <StatusBadge variant={supply.retrieval_supply.snapshots.available > 0 ? "success" : "neutral"}>
                          可用快照 {supply.retrieval_supply.snapshots.available} / {supply.retrieval_supply.snapshots.total}
                        </StatusBadge>
                      </div>
                      <p className="text-xs leading-5 text-slate-600">
                        固定指定业务日的现行文档版本白名单与向量空间身份，供 RAG 检索对照与知识联动 Agent 评测只读消费。
                      </p>
                      <dl className="grid grid-cols-2 gap-3 rounded-lg bg-slate-50/80 p-3 text-xs sm:grid-cols-3">
                        <div>
                          <dt className="text-slate-500">现行有效文档</dt>
                          <dd className="mt-1 font-mono text-base font-semibold tabular-nums text-slate-950">
                            {supply.retrieval_supply.served_documents}
                          </dd>
                        </div>
                        <div>
                          <dt className="text-slate-500">业务基准日</dt>
                          <dd className="mt-1 font-mono font-medium text-slate-900">
                            {supply.retrieval_supply.business_date}
                          </dd>
                        </div>
                        <div className="col-span-2 sm:col-span-1">
                          <dt className="text-slate-500">向量空间身份</dt>
                          <dd className="mt-1 break-all font-mono text-slate-800">
                            {supply.retrieval_supply.embedding_identity.embedding_provider || "默认"} /{" "}
                            {supply.retrieval_supply.embedding_identity.embedding_model || "未指定"}
                            {supply.retrieval_supply.embedding_identity.embedding_dim
                              ? ` (${supply.retrieval_supply.embedding_identity.embedding_dim}d)`
                              : ""}
                          </dd>
                        </div>
                      </dl>
                      {supply.retrieval_supply.snapshots.latest ? (
                        <div className="rounded-lg border border-slate-200 px-3 py-2.5 text-xs">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="font-medium text-slate-900">
                              最新快照：{supply.retrieval_supply.snapshots.latest.name}
                            </span>
                            <StatusBadge
                              variant={
                                supply.retrieval_supply.snapshots.latest.status === "available" ? "neutral" : "warning"
                              }
                            >
                              {supply.retrieval_supply.snapshots.latest.status === "available"
                                ? "来源完整"
                                : "来源不可用"}
                            </StatusBadge>
                          </div>
                          <p className="mt-1 text-slate-500">
                            基准日 {supply.retrieval_supply.snapshots.latest.business_date} ·{" "}
                            {supply.retrieval_supply.snapshots.latest.version_count} 个文档版本
                          </p>
                          {supply.retrieval_supply.snapshots.latest.unavailable_reason ? (
                            <p className="mt-1 text-amber-800">
                              失效原因：{supply.retrieval_supply.snapshots.latest.unavailable_reason}
                            </p>
                          ) : null}
                        </div>
                      ) : (
                        <p className="text-xs text-slate-500">尚未创建知识快照，请先冻结一份基线快照。</p>
                      )}
                      <div className="flex flex-wrap items-center gap-3 pt-1 text-sm">
                        <Button size="sm" variant="secondary" onClick={() => setTab("snapshots")}>
                          管理知识快照
                        </Button>
                        {supply.retrieval_supply.snapshots.latest?.status === "available" ? (
                          <Link
                            href={`/eval?kb=${kb}&mode=platform&tab=runs&snapshot=${encodeURIComponent(supply.retrieval_supply.snapshots.latest.id)}`}
                            className="text-brand-700 hover:underline"
                          >
                            以最新快照发起评测 →
                          </Link>
                        ) : null}
                      </div>
                    </section>

                    <section className="space-y-3 rounded-lg border border-slate-200 bg-white p-5">
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div>
                          <p className="text-xs font-medium text-brand-700">下游二 · 离线评测与回流供给</p>
                          <h2 className="mt-0.5 text-base font-semibold text-slate-950">线上脱敏样本池与草稿轮换</h2>
                        </div>
                        <StatusBadge variant={supply.evaluation_supply.sampling.enabled ? "info" : "neutral"}>
                          {supply.evaluation_supply.sampling.enabled ? "自动采样已开启" : "自动采样未开启"}
                        </StatusBadge>
                      </div>
                      <p className="text-xs leading-5 text-slate-600">
                        仅采集正常试用会话与有效用户反馈的用户原文（排除私有 Memory 与 Demo），每次读取和导出实时复验来源权限。
                      </p>
                      <dl className="grid grid-cols-2 gap-3 rounded-lg bg-slate-50/80 p-3 text-xs sm:grid-cols-4">
                        <div>
                          <dt className="text-slate-500">待标注样本</dt>
                          <dd className="mt-1 font-mono text-base font-semibold tabular-nums text-slate-950">
                            {supply.evaluation_supply.sample_pool.visible_pending}
                          </dd>
                        </div>
                        <div>
                          <dt className="text-slate-500">已标注可用</dt>
                          <dd className="mt-1 font-mono text-base font-semibold tabular-nums text-emerald-800">
                            {supply.evaluation_supply.sample_pool.visible_annotated}
                          </dd>
                          <dd className="mt-0.5 text-[11px] text-slate-500">
                            RAG {supply.evaluation_supply.sample_pool.annotated_by_kind.rag} · Agent{" "}
                            {supply.evaluation_supply.sample_pool.annotated_by_kind.agent}
                          </dd>
                        </div>
                        <div>
                          <dt className="text-slate-500">未入集且无泄漏</dt>
                          <dd className="mt-1 font-mono text-base font-semibold tabular-nums text-slate-950">
                            {supply.evaluation_supply.sample_pool.unused_acceptance_eligible}
                          </dd>
                          <dd className="mt-0.5 text-[11px] text-slate-500">
                            轮换缺口 {supply.evaluation_supply.sampling.shortage}
                          </dd>
                        </div>
                        <div>
                          <dt className="text-slate-500">撤权已隔离</dt>
                          <dd className="mt-1 font-mono text-base font-semibold tabular-nums text-slate-700">
                            {supply.evaluation_supply.sample_pool.revoked_or_unavailable}
                          </dd>
                          <dd className="mt-0.5 text-[11px] text-slate-500">正文已屏蔽</dd>
                        </div>
                      </dl>
                      {supply.evaluation_supply.sampling.blocked_error ? (
                        <Alert variant="warning">
                          上次自动轮换因草稿含失效来源被阻断（{supply.evaluation_supply.sampling.blocked_error}），请清理失效草稿来源后恢复。
                        </Alert>
                      ) : null}
                      <div className="flex flex-wrap items-center gap-2 pt-1">
                        {supply.evaluation_supply.sampling.enabled ? (
                          <Button
                            size="sm"
                            variant="secondary"
                            disabled={busy}
                            onClick={() =>
                              void action(async () => {
                                await collectOnlineSamples(token!, kb);
                                setSupplyMessage("已完成线上样本采集与回流草稿轮换检查。");
                              })
                            }
                          >
                            立即采集并检查轮换
                          </Button>
                        ) : null}
                        {(supply.evaluation_supply.online_draft_preflight?.revoked_or_invalid_cases ?? 0) > 0 ||
                        Boolean(supply.evaluation_supply.sampling.blocked_error) ? (
                          <Button
                            size="sm"
                            variant="secondary"
                            disabled={busy}
                            onClick={() =>
                              void action(async () => {
                                const res = await repairSupplyDraft(token!, kb);
                                setSupplyMessage(
                                  `已剔除 ${res.evicted_cases} 条失效来源草稿，保留 ${res.retained_cases} 条合法样本。`,
                                );
                              })
                            }
                          >
                            清理失效草稿来源
                          </Button>
                        ) : null}
                        <Link
                          href={`/eval?kb=${kb}&mode=workbench`}
                          className="px-1 text-sm text-brand-700 hover:underline"
                        >
                          前往采样策略与人工标注 →
                        </Link>
                      </div>
                    </section>
                  </div>

                  {supply.evaluation_supply.online_draft_preflight ? (
                    <section className="space-y-3 rounded-lg border border-slate-200 bg-white p-5">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div>
                          <h3 className="text-sm font-semibold text-slate-950">
                            现网回流草稿 · 正式验收资格预检（{supply.evaluation_supply.online_draft_preflight.dataset_name}）
                          </h3>
                          <p className="mt-0.5 text-xs text-slate-500">
                            轮换仅更新草稿；满足独立去重 ≥100 条、RAG/Agent 各 ≥20 条且零开发泄漏后，需在评测台显式发布不可变版本。
                          </p>
                        </div>
                        <StatusBadge
                          variant={supply.evaluation_supply.online_draft_preflight.acceptance_ready ? "success" : "warning"}
                        >
                          {supply.evaluation_supply.online_draft_preflight.acceptance_ready
                            ? "满足正式验收供给条件"
                            : "尚未满足验收门槛"}
                        </StatusBadge>
                      </div>
                      <dl className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-5">
                        <div className="rounded border border-slate-200 px-3 py-2">
                          <dt className="text-slate-500">有效样本总数</dt>
                          <dd className="mt-0.5 font-mono font-semibold tabular-nums text-slate-900">
                            {supply.evaluation_supply.online_draft_preflight.valid_cases} / 100
                          </dd>
                        </div>
                        <div className="rounded border border-slate-200 px-3 py-2">
                          <dt className="text-slate-500">RAG 样本</dt>
                          <dd className="mt-0.5 font-mono font-semibold tabular-nums text-slate-900">
                            {supply.evaluation_supply.online_draft_preflight.rag_cases} / 20
                          </dd>
                        </div>
                        <div className="rounded border border-slate-200 px-3 py-2">
                          <dt className="text-slate-500">Agent 样本</dt>
                          <dd className="mt-0.5 font-mono font-semibold tabular-nums text-slate-900">
                            {supply.evaluation_supply.online_draft_preflight.agent_cases} / 20
                          </dd>
                        </div>
                        <div className="rounded border border-slate-200 px-3 py-2">
                          <dt className="text-slate-500">开发历史泄漏</dt>
                          <dd
                            className={`mt-0.5 font-mono font-semibold tabular-nums ${
                              supply.evaluation_supply.online_draft_preflight.development_conflict_count > 0
                                ? "text-red-700"
                                : "text-emerald-800"
                            }`}
                          >
                            {supply.evaluation_supply.online_draft_preflight.development_conflict_count} 题
                          </dd>
                        </div>
                        <div className="rounded border border-slate-200 px-3 py-2">
                          <dt className="text-slate-500">核心集重叠 / 失效来源</dt>
                          <dd className="mt-0.5 font-mono font-semibold tabular-nums text-slate-900">
                            {supply.evaluation_supply.online_draft_preflight.core_overlap_count} /{" "}
                            {supply.evaluation_supply.online_draft_preflight.revoked_or_invalid_cases}
                          </dd>
                        </div>
                      </dl>
                      {supply.evaluation_supply.online_draft_preflight.blocking_reasons.length > 0 ? (
                        <p className="text-xs text-amber-800">
                          待解决项：
                          {supply.evaluation_supply.online_draft_preflight.blocking_reasons
                            .map((code) => preflightReasonLabels[code] ?? code)
                            .join("；")}
                        </p>
                      ) : null}
                    </section>
                  ) : null}

                  <section className="space-y-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <h3 id="supply-packages-caption" className="text-sm font-semibold text-slate-950">
                          已发布评测题集版本供给清单与消费血缘
                        </h3>
                        <p className="text-xs text-slate-500">
                          仅展示当前通过来源复验的冻结版本；导出前再次执行实时来源授权校验。
                        </p>
                      </div>
                      <Link href={`/eval?kb=${kb}&mode=platform`} className="text-sm text-brand-700 hover:underline">
                        前往评测中台发布新版本 →
                      </Link>
                    </div>
                    {supply.evaluation_supply.published_packages.length === 0 ? (
                      <EmptyState
                        title="尚无已发布的评测数据包"
                        description="在评测中台保存题集草稿并发布版本后，这里会展示快照关联、防泄漏预检与评测消费记录。"
                      />
                    ) : (
                      <div
                        tabIndex={0}
                        role="region"
                        aria-labelledby="supply-packages-caption"
                        className="overflow-x-auto rounded-lg border border-slate-200 bg-white"
                      >
                        <table className="min-w-full border-collapse text-left text-sm">
                          <thead className="sticky top-0 border-b border-slate-200 bg-slate-50 text-xs font-medium text-slate-600">
                            <tr>
                              <th scope="col" className="px-4 py-3">
                                数据集版本
                              </th>
                              <th scope="col" className="px-4 py-3">
                                题量分布
                              </th>
                              <th scope="col" className="px-4 py-3">
                                知识快照状态
                              </th>
                              <th scope="col" className="px-4 py-3">
                                验收隔离预检
                              </th>
                              <th scope="col" className="px-4 py-3">
                                下游消费记录
                              </th>
                              <th scope="col" className="px-4 py-3 text-right">
                                供给操作
                              </th>
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-slate-200">
                            {supply.evaluation_supply.published_packages.map((pkg) => (
                              <tr key={pkg.version_id} className="hover:bg-slate-50/70">
                                <th scope="row" className="px-4 py-3 font-medium text-slate-900">
                                  <div className="space-y-1">
                                    <p className="[overflow-wrap:anywhere]">
                                      {pkg.dataset_name} · v{pkg.version_no}
                                    </p>
                                    <div className="flex flex-wrap items-center gap-1.5 text-xs font-normal text-slate-500">
                                      <StatusBadge variant="neutral" dot={false}>
                                        {supplyRoleLabels[pkg.dataset_role] ?? pkg.dataset_role}
                                      </StatusBadge>
                                      <span className="font-mono">{pkg.dataset_hash.slice(0, 10)}</span>
                                    </div>
                                  </div>
                                </th>
                                <td className="whitespace-nowrap px-4 py-3 text-xs text-slate-700">
                                  共 {pkg.case_count} 题（RAG {pkg.rag_count} / Agent {pkg.agent_count}）
                                </td>
                                <td className="whitespace-nowrap px-4 py-3 text-xs">
                                  {!pkg.requires_snapshot && !pkg.snapshot_id ? (
                                    <span className="text-slate-500">隔离沙箱（免快照）</span>
                                  ) : pkg.snapshot_status === "available" ? (
                                    <StatusBadge variant="success">快照完整</StatusBadge>
                                  ) : (
                                    <StatusBadge variant="warning">快照不可用</StatusBadge>
                                  )}
                                </td>
                                <td className="whitespace-nowrap px-4 py-3 text-xs">
                                  {pkg.dataset_role === "development" ? (
                                    <span className="text-slate-500">开发调优集（允许重跑）</span>
                                  ) : pkg.development_conflict_count > 0 ? (
                                    <StatusBadge variant="error">
                                      开发泄漏 {pkg.development_conflict_count} 题
                                    </StatusBadge>
                                  ) : (
                                    <StatusBadge variant="success">无开发泄漏</StatusBadge>
                                  )}
                                </td>
                                <td className="whitespace-nowrap px-4 py-3 text-xs text-slate-700">
                                  运行 {pkg.task_count} 次（完成 {pkg.completed_task_count}） · 待处理问题{" "}
                                  {pkg.open_issue_count}
                                </td>
                                <td className="whitespace-nowrap px-4 py-3 text-right text-xs">
                                  <div className="inline-flex items-center gap-2">
                                    <Button
                                      size="sm"
                                      variant="ghost"
                                      disabled={busy}
                                      onClick={() =>
                                        void action(async () => {
                                          const exported = await exportDatasetVersion(
                                            token!,
                                            pkg.dataset_id,
                                            pkg.version_id,
                                          );
                                          downloadSupplyJson(
                                            exported,
                                            `${pkg.dataset_name}-v${pkg.version_no}.json`,
                                          );
                                        })
                                      }
                                    >
                                      导出 JSON
                                    </Button>
                                    <Link
                                      href={`/eval?kb=${kb}&mode=platform&tab=runs${pkg.snapshot_id ? `&snapshot=${encodeURIComponent(pkg.snapshot_id)}` : ""}`}
                                      className="font-medium text-brand-700 hover:underline"
                                    >
                                      去评测 →
                                    </Link>
                                  </div>
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </section>
                </section>
              ))}

            {!["snapshots", "supply"].includes(tab) && (page > 0 || count === PAGE_SIZE) && (
              <div className="flex items-center justify-between border-t border-slate-200 pt-4">
                <span className="text-xs text-slate-500">
                  第 {page + 1} 页 · 本页 {count} 条
                </span>
                <div className="flex gap-2">
                  <Button size="sm" variant="secondary" disabled={page === 0} onClick={() => setPage((p) => p - 1)}>
                    上一页
                  </Button>
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={count < PAGE_SIZE}
                    onClick={() => setPage((p) => p + 1)}
                  >
                    下一页
                  </Button>
                </div>
              </div>
            )}
          </>
        )
      )}
    </main>
  );
}
