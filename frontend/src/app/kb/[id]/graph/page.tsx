"use client";

import { useParams } from "next/navigation";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  buildGraph,
  getGraphStats,
  listJobs,
} from "@/lib/api/domains/documents";
import type { GraphStats } from "@/lib/api/domains/documents";
import type { IngestJob } from "@/lib/api/types";
import { Button, ButtonLink } from "@/components/ui/button";
import { StatusBadge } from "@/components/ui/status-badge";
import { Alert } from "@/components/ui/alert";
import { ListSkeleton } from "@/components/ui/skeleton";
import { EmptyState } from "@/components/ui/empty-state";
import { useKbWorkspace } from "@/components/kb-workspace-context";
import { useAppSession } from "@/components/app-session-provider";
import { jobTypeLabel, statusLabel } from "@/lib/status-labels";

function formatDate(value: string) {
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
}

export default function GraphPage() {
  const params = useParams<{ id: string }>();
  const kbId = params.id;
  const { knowledgeBase, loading: knowledgeBaseLoading } = useKbWorkspace();
  const { token, user } = useAppSession();
  const [stats, setStats] = useState<GraphStats | null>(null);
  const [jobs, setJobs] = useState<IngestJob[]>([]);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [loading, setLoading] = useState(true);
  const [building, setBuilding] = useState(false);
  const loadRequestId = useRef(0);
  const buildRequestId = useRef(0);

  const graphJobs = useMemo(
    () => jobs.filter((job) => job.type === "extract_graph"),
    [jobs],
  );
  const graphEnabled = Boolean(knowledgeBase?.enabled_tools.includes("graph"));
  const hasActiveJob = graphJobs.some(
    (job) => job.status === "pending" || job.status === "running",
  );
  const canBuild = Boolean(
    graphEnabled
    && knowledgeBase?.current_user_permission !== "read",
  );

  const load = useCallback(async (background = false) => {
    const currentRequest = ++loadRequestId.current;
    if (!token) {
      if (loadRequestId.current === currentRequest) setLoading(false);
      return;
    }
    setError("");
    if (!background) setLoading(true);
    try {
      const [nextStats, nextJobs] = await Promise.all([
        getGraphStats(token, kbId),
        listJobs(token, kbId, { limit: 50 }),
      ]);
      if (loadRequestId.current !== currentRequest) return;
      setStats(nextStats);
      setJobs(nextJobs);
    } catch (err) {
      if (loadRequestId.current === currentRequest) {
        setError(err instanceof Error ? err.message : "知识图谱信息加载失败");
      }
    } finally {
      if (loadRequestId.current === currentRequest) setLoading(false);
    }
  }, [kbId, token]);

  useEffect(() => {
    loadRequestId.current += 1;
    buildRequestId.current += 1;
    setStats(null);
    setJobs([]);
    setError("");
    setNotice("");
    setBuilding(false);
    if (knowledgeBaseLoading || !knowledgeBase) return;
    if (graphEnabled) void load();
    else setLoading(false);
    return () => {
      loadRequestId.current += 1;
      buildRequestId.current += 1;
    };
  }, [graphEnabled, kbId, knowledgeBase, knowledgeBaseLoading, load]);

  // 有进行中的图谱任务时自动轮询刷新进度与统计。
  useEffect(() => {
    if (!token || !hasActiveJob) return;
    const timer = window.setInterval(() => {
      void load(true);
    }, 5000);
    return () => window.clearInterval(timer);
  }, [token, hasActiveJob, load]);

  async function handleBuild() {
    if (!token) return;
    const currentRequest = ++buildRequestId.current;
    setBuilding(true);
    setError("");
    setNotice("");
    try {
      const res = await buildGraph(token, kbId);
      if (buildRequestId.current !== currentRequest) return;
      setNotice(
        res.status === "already_queued"
          ? "已有进行中的构建任务,正在复用。"
          : "已提交图谱构建任务,正在后台处理。",
      );
      await load(true);
    } catch (err) {
      if (buildRequestId.current === currentRequest) {
        setError(err instanceof Error ? err.message : "提交构建任务失败");
      }
    } finally {
      if (buildRequestId.current === currentRequest) setBuilding(false);
    }
  }

  if (!token) {
    return (
      <main className="space-y-6">
        <h2 className="text-lg font-semibold text-slate-950">知识图谱</h2>
        <Alert variant="warning" className="mt-6">
          您当前未登录，请先
          <Link href="/login" className="mx-1 font-semibold text-brand-600 underline hover:text-brand-700">
            登录系统
          </Link>
          以查看和构建知识图谱。
        </Alert>
      </main>
    );
  }

  if (!knowledgeBaseLoading && knowledgeBase && !graphEnabled) {
    return (
      <main className="space-y-6">
        <div className="border-b border-slate-200 pb-5">
          <h2 className="text-lg font-semibold text-slate-950">知识图谱</h2>
          <p className="mt-1 text-sm text-slate-600">当前平台尚未为知识库启用 GraphRAG。</p>
        </div>
        <Alert variant="info" title="GraphRAG 未启用">
          <p>启用条件：平台管理员需在“系统设置 → 检索策略”开启 GraphRAG。启用后，知识库会显示图谱构建入口。</p>
          {user?.role === "admin" ? (
            <div className="mt-3"><ButtonLink href="/admin/settings" size="sm">前往系统设置</ButtonLink></div>
          ) : <p className="mt-2">请联系平台管理员完成配置。</p>}
        </Alert>
      </main>
    );
  }

  return (
    <main className="space-y-6">
      <div className="flex flex-col gap-4 border-b border-slate-200 pb-5 sm:flex-row sm:items-start sm:justify-between">
        <div><h2 className="text-lg font-semibold text-slate-950">知识图谱</h2><p className="mt-1 text-sm text-slate-600">查看实体关系规模，并按当前文档构建或重建图谱。</p></div>
        <div className="flex flex-wrap items-center gap-2">
            <ButtonLink href={`/kb/${kbId}/jobs`} variant="secondary" size="sm">
              查看活动
            </ButtonLink>
            {canBuild ? <Button
              type="button"
              variant="primary"
              size="sm"
              onClick={() => void handleBuild()}
              loading={building}
              disabled={hasActiveJob}
              className="bg-brand-600 hover:bg-brand-700"
            >
              {hasActiveJob ? "构建进行中…" : "构建/重建图谱"}
            </Button> : null}
        </div>
      </div>

      {error && <Alert variant="error">{error}</Alert>}
      {notice && (
        <Alert variant="success" dismissible>
          {notice}
        </Alert>
      )}

      {loading ? (
        <ListSkeleton />
      ) : (
        <>
          <div className="grid border-y border-slate-200 sm:grid-cols-2">
            <div className="px-4 py-4 sm:border-r sm:border-slate-200">
              <p className="text-xs font-medium text-slate-600">实体</p>
              <p className="mt-1 font-mono text-2xl font-semibold text-slate-950">{stats?.entities ?? 0}</p>
            </div>
            <div className="border-t border-slate-200 px-4 py-4 sm:border-t-0">
              <p className="text-xs font-medium text-slate-600">关系</p>
              <p className="mt-1 font-mono text-2xl font-semibold text-slate-950">{stats?.relations ?? 0}</p>
            </div>
          </div>

          <div className="space-y-3">
            <h2 className="text-base font-semibold text-slate-950">构建历史</h2>
            {graphJobs.length === 0 ? (
              <EmptyState
                title="暂无图谱构建任务"
                description={canBuild ? "使用上方“构建/重建图谱”操作，按当前文档抽取实体与关系。" : "当前尚无图谱任务；拥有编辑权限的成员可以发起构建。"}
                iconType="database"
              />
            ) : (
              <div className="divide-y divide-slate-200 border-y border-slate-200 bg-white">
                {graphJobs.map((job) => (
                  <article key={job.id} className="grid gap-3 px-4 py-4 md:grid-cols-[minmax(0,1fr)_110px_140px] md:items-center md:px-5">
                    <div className="min-w-0"><h3 className="text-sm font-medium text-slate-950">{jobTypeLabel(job.type)}</h3><p className="mt-1 text-xs text-slate-600">{formatDate(job.created_at)}{job.attempts ? `，已重试 ${job.attempts} 次` : ""}</p>{job.error ? <details className="mt-2 min-w-0 text-xs text-red-700 [overflow-wrap:anywhere]"><summary className="cursor-pointer font-medium">{job.error}</summary><p className="mt-1 text-slate-600">任务 ID：{job.id}</p></details> : null}</div>
                    <div><StatusBadge status={job.status}>{statusLabel(job.status)}</StatusBadge></div>
                    <div className="text-left md:text-right">{job.status === "pending" || job.status === "running" ? <div className="inline-flex min-w-24 flex-col gap-1"><span className="font-mono text-xs text-slate-700">{job.progress}%</span><span className="h-1 overflow-hidden rounded-full bg-slate-100"><span className="block h-full bg-brand-600 transition-[width] duration-150" style={{ width: `${Math.max(0, Math.min(100, job.progress))}%` }} /></span></div> : <span className="text-xs text-slate-600">{job.status === "failed" ? "查看错误" : "已完成"}</span>}</div>
                  </article>
                ))}
              </div>
            )}
          </div>
        </>
      )}
    </main>
  );
}
