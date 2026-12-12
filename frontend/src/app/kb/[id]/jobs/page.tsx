"use client";

import { useParams } from "next/navigation";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useKbWorkspace } from "@/components/kb-workspace-context";
import { cancelJob, retryJob, listJobs } from "@/lib/api/domains/documents";
import { getStoredToken } from "@/lib/api/transport";
import type { IngestJob } from "@/lib/api/types";
import { Button, ButtonLink } from "@/components/ui/button";
import { Select } from "@/components/ui/input";
import { Checkbox } from "@/components/ui/toggle";
import { StatusBadge } from "@/components/ui/status-badge";
import { Alert } from "@/components/ui/alert";
import { ListSkeleton } from "@/components/ui/skeleton";
import { EmptyState } from "@/components/ui/empty-state";
import { jobTypeLabel, statusLabel } from "@/lib/status-labels";
import { isActiveJobStatus, mergeJobsPreservingOrder } from "@/lib/job-state";

const PAGE_SIZE = 50;

function formatDate(value: string) {
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
}

export default function JobsPage() {
  const params = useParams<{ id: string }>();
  const kbId = params.id;
  const { knowledgeBase } = useKbWorkspace();
  const [token] = useState(() => getStoredToken());
  const [items, setItems] = useState<IngestJob[]>([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [hasMore, setHasMore] = useState(false);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [cancellingId, setCancellingId] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [typeFilter, setTypeFilter] = useState("");
  const loadRequestId = useRef(0);
  const itemsRef = useRef(items);
  itemsRef.current = items;

  const hasActiveJob = items.some((job) => (job.retryable && job.failure_kind !== "enqueue_failed") || isActiveJobStatus(job.status));
  const types = useMemo(
    () => Array.from(new Set(items.map((job) => job.type))).sort(),
    [items],
  );
  const visibleItems = useMemo(
    () => typeFilter ? items.filter((job) => job.type === typeFilter) : items,
    [items, typeFilter],
  );

  async function retry(job: IngestJob) {
    setCancellingId(job.id);
    try {
      await retryJob(token, job.id);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "重试失败");
    } finally {
      setCancellingId("");
    }
  }

  async function cancel(job: IngestJob) {
    setCancellingId(job.id);
    setError("");
    try {
      const updated = await cancelJob(token, job.id);
      setItems((current) => mergeJobsPreservingOrder(current, [updated]));
    } catch (err) {
      setError(err instanceof Error ? err.message : "取消任务失败");
    } finally {
      setCancellingId("");
    }
  }

  const load = useCallback(async (
    mode: "replace" | "background" | "append" = "replace",
  ) => {
    const currentRequest = ++loadRequestId.current;
    if (!token) {
      if (loadRequestId.current === currentRequest) {
        setLoading(false);
        setRefreshing(false);
        setLoadingMore(false);
      }
      return;
    }

    setError("");
    setLoading(mode === "replace");
    setRefreshing(mode === "background");
    setLoadingMore(mode === "append");
    try {
      const loadedCount = itemsRef.current.length;
      const nextItems = mode === "background"
        ? Array.from(
            new Map(
              (await Promise.all(
                Array.from(
                  { length: Math.max(1, Math.ceil(loadedCount / PAGE_SIZE)) },
                  (_, page) => listJobs(token, kbId, {
                    status: statusFilter || undefined,
                    limit: PAGE_SIZE,
                    offset: page * PAGE_SIZE,
                  }),
                ),
              )).flat().map((item) => [item.id, item]),
            ).values(),
          )
        : await listJobs(token, kbId, {
            status: statusFilter || undefined,
            limit: PAGE_SIZE,
            offset: mode === "append" ? loadedCount : 0,
          });
      if (loadRequestId.current !== currentRequest) return;

      if (mode === "append") {
        setItems((current) => mergeJobsPreservingOrder(current, nextItems));
      } else if (mode === "background" && !statusFilter) {
        // 后台刷新只替换当前行的数据，保留用户已看到的顺序和滚动位置。
        setItems((current) => mergeJobsPreservingOrder(current, nextItems));
      } else {
        setItems(nextItems);
      }
      if (mode !== "background") setHasMore(nextItems.length === PAGE_SIZE);
    } catch (err) {
      if (loadRequestId.current === currentRequest) {
        setError(err instanceof Error ? err.message : "任务加载失败");
      }
    } finally {
      if (loadRequestId.current === currentRequest) {
        setLoading(false);
        setRefreshing(false);
        setLoadingMore(false);
      }
    }
  }, [kbId, statusFilter, token]);

  useEffect(() => {
    loadRequestId.current += 1;
    setItems([]);
    setHasMore(false);
    setError("");
    void load();
    return () => {
      loadRequestId.current += 1;
    };
  }, [load]);

  useEffect(() => {
    if (!token || !autoRefresh || !hasActiveJob) return;
    const timer = window.setInterval(() => {
      void load("background");
    }, 5000);
    return () => window.clearInterval(timer);
  }, [autoRefresh, hasActiveJob, load, token]);

  if (!token) {
    return (
      <main className="space-y-6">
        <h2 className="text-base font-semibold text-slate-950">处理记录</h2>
        <Alert variant="warning">
          您当前未登录，请先
          <Link href="/login" className="mx-1 font-semibold text-brand-600 underline hover:text-brand-700">登录系统</Link>
          以查看处理记录。
        </Alert>
      </main>
    );
  }

  return (
    <main className="space-y-5">
      <div className="flex flex-col gap-4 border-b border-slate-200 pb-4 lg:flex-row lg:items-end lg:justify-between">
        <div>
          <h2 className="text-base font-semibold text-slate-950">处理记录</h2>
          <p className="mt-1 text-sm text-slate-600">按时间查看文档解析、索引和图谱任务。</p>
        </div>
        <div className="flex flex-wrap items-end gap-2">
          <div className="w-32"><Select label="状态" value={statusFilter} onChange={(event) => setStatusFilter(event.target.value)}><option value="">全部状态</option><option value="pending">等待中</option><option value="running">处理中</option><option value="cancel_requested">正在取消</option><option value="completed">已完成</option><option value="failed">失败</option><option value="cancelled">已取消</option></Select></div>
          <div className="w-36"><Select label="类型" value={typeFilter} onChange={(event) => setTypeFilter(event.target.value)}><option value="">全部类型</option>{types.map((type) => <option key={type} value={type}>{jobTypeLabel(type)}</option>)}</Select></div>
          <label className="flex min-h-10 items-center gap-2 px-1 text-xs text-slate-700">
            <Checkbox checked={autoRefresh} onChange={(event) => setAutoRefresh(event.target.checked)} />
            自动刷新
          </label>
          <Button type="button" onClick={() => void load("background")} variant="secondary" size="sm" loading={refreshing}>刷新</Button>
          <ButtonLink href={`/kb/${kbId}/documents`} size="sm">返回文档</ButtonLink>
        </div>
      </div>

      {error ? <Alert variant="error">{error}</Alert> : null}

      {loading ? <ListSkeleton /> : visibleItems.length === 0 ? (
        <EmptyState title={items.length ? "没有匹配的处理记录" : "暂无处理记录"} description={items.length ? "调整状态或类型筛选条件。" : "上传文档或发起图谱构建后，处理记录会显示在这里。"} iconType="database" />
      ) : (
        <div className="overflow-hidden rounded-lg border border-slate-200 bg-white">
          <div className="hidden grid-cols-[minmax(0,1fr)_110px_110px] gap-4 border-b border-slate-200 bg-slate-50 px-5 py-3 text-xs font-medium text-slate-600 md:grid"><span>任务</span><span>状态</span><span className="text-right">进度</span></div>
          <div className="divide-y divide-slate-200">
            {visibleItems.map((job) => {
              const active = isActiveJobStatus(job.status);
              return (
                <article key={job.id} className="grid gap-3 px-4 py-4 md:grid-cols-[minmax(0,1fr)_110px_110px] md:items-center md:gap-4 md:px-5">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2"><h3 className="text-sm font-medium text-slate-950">{jobTypeLabel(job.type)}</h3><span className="text-xs text-slate-600">{formatDate(job.created_at)}</span></div>
                    <p className="mt-1 truncate text-xs text-slate-600">{job.document_id ? `文档 ${job.document_id}` : "知识库级任务"}{job.attempts ? `，已尝试 ${job.attempts} 次` : ""}</p>
                    {job.status === "failed" && job.error ? <details className="mt-2 min-w-0 text-xs text-red-700"><summary className="cursor-pointer font-medium [overflow-wrap:anywhere]">{job.error}</summary><p className="mt-1 text-slate-600 [overflow-wrap:anywhere]">任务 ID：{job.id}</p></details> : null}
                    {job.status === "completed" ? <p className="mt-1 text-xs text-emerald-700">处理已完成</p> : null}
                    {job.status === "cancel_requested" ? <p className="mt-1 text-xs text-amber-700">正在停止任务</p> : null}
                  </div>
                  <div><StatusBadge status={job.status}>{statusLabel(job.status)}</StatusBadge></div>
                  <div className="text-left md:text-right">
                    {job.manual_retry_allowed && knowledgeBase?.current_user_permission === "owner" && (
                      <Button size="sm" disabled={!!cancellingId} onClick={() => void retry(job)}>重试原版本</Button>
                    )}
                    {active ? <div className="inline-flex min-w-24 flex-col gap-1"><span className="text-xs font-medium tabular-nums text-slate-700">{job.progress}%</span><span className="h-1 overflow-hidden rounded-full bg-slate-100"><span className="block h-full bg-brand-600 transition-[width] duration-150" style={{ width: `${Math.max(0, Math.min(100, job.progress))}%` }} /></span><span className="text-xs tabular-nums text-slate-500">进度序号 {job.progress_seq}</span>{job.heartbeat_at ? <span className="text-xs tabular-nums text-slate-500">心跳 {formatDate(job.heartbeat_at)}</span> : null}{job.status !== "cancel_requested" ? <Button type="button" variant="ghost" size="sm" loading={cancellingId === job.id} onClick={() => void cancel(job)}>取消</Button> : null}</div> : <span className="text-xs text-slate-600">{job.status === "failed" ? ((job.retryable && job.failure_kind !== "enqueue_failed") ? "等待自动重试" : "查看错误") : job.status === "cancelled" ? "已取消" : "已完成"}</span>}
                  </div>
                </article>
              );
            })}
          </div>
        </div>
      )}

      {hasMore && !loading ? <div className="flex justify-center"><Button type="button" variant="secondary" loading={loadingMore} onClick={() => void load("append")}>加载更多</Button></div> : null}
    </main>
  );
}
