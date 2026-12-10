"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { listAuditLogs } from "@/lib/api/domains/audit";
import type { AuditLog } from "@/lib/api/types";
import { useAppSession } from "@/components/app-session-provider";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Drawer } from "@/components/ui/drawer";
import { EmptyState } from "@/components/ui/empty-state";
import { Input, Select } from "@/components/ui/input";
import { PageHeader } from "@/components/ui/page-header";
import { ListSkeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status-badge";

const PAGE_SIZE = 25;

type ActionCategory = "all" | "config" | "approval" | "knowledge" | "auth" | "other";

const categoryOptions: Array<{ value: ActionCategory; label: string }> = [
  { value: "all", label: "全部动作" },
  { value: "config", label: "配置与模型" },
  { value: "approval", label: "任务与审批" },
  { value: "knowledge", label: "知识库与文档" },
  { value: "auth", label: "用户与权限" },
  { value: "other", label: "其他事件" },
];

function classifyAction(action: string): Exclude<ActionCategory, "all"> {
  const lower = action.toLowerCase();
  if (lower.includes("approval") || lower.includes("agent") || lower.includes("ticket")) return "approval";
  if (lower.includes("setting") || lower.includes("provider") || lower.includes("price") || lower.includes("policy") || lower.includes("budget")) return "config";
  if (lower.includes("document") || lower.includes("kb") || lower.includes("knowledge") || lower.includes("ingest") || lower.includes("eval") || lower.includes("snapshot")) return "knowledge";
  if (lower.includes("user") || lower.includes("auth") || lower.includes("login") || lower.includes("member") || lower.includes("workspace") || lower.includes("permission")) return "auth";
  return "other";
}

function actionBadgeMeta(action: string): { label: string; variant: "success" | "warning" | "error" | "info" | "neutral" | "brand" } {
  const lower = action.toLowerCase();
  if (lower.includes("delete") || lower.includes("reject") || lower.includes("disable") || lower.includes("revoke") || lower.includes("fail")) {
    return { label: "风险 / 拒绝", variant: "error" };
  }
  const category = classifyAction(action);
  switch (category) {
    case "config":
      return { label: "配置变更", variant: "neutral" };
    case "approval":
      return { label: "任务审批", variant: "brand" };
    case "knowledge":
      return { label: "知识治理", variant: "neutral" };
    case "auth":
      return { label: "权限账号", variant: "neutral" };
    default:
      return { label: "系统事件", variant: "neutral" };
  }
}

function formatDate(value: string) {
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(new Date(value));
}

function shortId(value: string | null) {
  return value ? value.slice(0, 8) : "-";
}

function formatMetadata(value: Record<string, unknown>) {
  const entries = Object.entries(value);
  if (!entries.length) return "-";
  return entries
    .slice(0, 3)
    .map(([key, item]) => `${key}: ${typeof item === "string" || typeof item === "number" || typeof item === "boolean" ? String(item) : JSON.stringify(item)}`)
    .join("；");
}

export default function AuditAdminPage() {
  const session = useAppSession();
  const token = session.token;
  const [items, setItems] = useState<AuditLog[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [search, setSearch] = useState("");
  const [category, setCategory] = useState<ActionCategory>("all");
  const [page, setPage] = useState(0);
  const [selected, setSelected] = useState<AuditLog | null>(null);
  const [copied, setCopied] = useState(false);

  const canView = Boolean(session.status === "authenticated" && session.user?.role === "admin" && !session.user.is_demo);

  const load = useCallback(async () => {
    if (!token || !canView) {
      setLoading(false);
      return;
    }
    setLoading(true);
    setError("");
    try {
      setItems(await listAuditLogs(token));
    } catch (err) {
      setError(err instanceof Error ? err.message : "审计日志加载失败");
    } finally {
      setLoading(false);
    }
  }, [canView, token]);

  useEffect(() => {
    if (session.status !== "loading") void load();
  }, [load, session.status]);

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return items.filter((item) => {
      if (category !== "all" && classifyAction(item.action) !== category) return false;
      if (!q) return true;
      const haystack = [
        item.action,
        item.resource_type,
        item.resource_id ?? "",
        item.actor_id ?? "",
        formatMetadata(item.metadata ?? {}),
        JSON.stringify(item.metadata ?? {}),
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(q);
    });
  }, [category, items, search]);

  const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const safePage = Math.min(page, totalPages - 1);
  const pageRows = useMemo(
    () => filtered.slice(safePage * PAGE_SIZE, (safePage + 1) * PAGE_SIZE),
    [filtered, safePage],
  );

  async function copySelectedJson() {
    if (!selected) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(selected, null, 2));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      setCopied(false);
    }
  }

  if (session.status === "loading") return <main className="app-page"><ListSkeleton /></main>;
  if (!canView) return <main className="app-page app-page--narrow"><Alert variant="error">403 权限不足。审计日志只对平台管理员开放。</Alert></main>;

  return (
    <main className="app-page space-y-5">
      <PageHeader
        title="审计日志"
        description="查看最近记录的系统审计事件。"
        actions={<Button type="button" size="sm" variant="secondary" onClick={() => void load()} disabled={loading}>刷新</Button>}
      />
      {error ? <Alert variant="error">{error}</Alert> : null}

      <div className="flex flex-wrap items-end justify-between gap-3 rounded-lg border border-slate-200 bg-white p-4">
        <div className="flex flex-1 flex-wrap items-end gap-3">
          <Input
            label="搜索事件"
            type="search"
            containerClassName="w-full sm:w-64"
            value={search}
            onChange={(event) => { setSearch(event.target.value); setPage(0); }}
            placeholder="动作、资源、操作者或详情"
          />
          <Select
            label="动作分类"
            containerClassName="w-full sm:w-44"
            value={category}
            onChange={(event) => { setCategory(event.target.value as ActionCategory); setPage(0); }}
          >
            {categoryOptions.map((option) => (
              <option key={option.value} value={option.value}>{option.label}</option>
            ))}
          </Select>
          {(search || category !== "all") ? (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => { setSearch(""); setCategory("all"); setPage(0); }}
            >
              重置筛选
            </Button>
          ) : null}
        </div>
        <p className="text-xs tabular-nums text-slate-500">
          匹配 {filtered.length} / 共 {items.length} 条 · 第 {safePage + 1} / {totalPages} 页
        </p>
      </div>

      {loading ? <ListSkeleton /> : filtered.length === 0 ? (
        <EmptyState
          title={items.length === 0 ? "暂无审计记录" : "没有匹配的审计事件"}
          description={items.length === 0 ? "系统产生可审计操作后会显示在这里。" : "请调整搜索关键词或动作分类。"}
          iconType={items.length === 0 ? "database" : "search"}
        />
      ) : (
        <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
          <div className="app-scroller overflow-x-auto">
            <table className="w-full min-w-[54rem] table-fixed text-left text-sm">
              <thead className="border-b border-slate-200 bg-slate-50/90 text-xs text-slate-600">
                <tr>
                  <th className="w-36 px-4 py-3 font-medium">时间</th>
                  <th className="w-56 px-3 py-3 font-medium">动作</th>
                  <th className="w-40 px-3 py-3 font-medium">资源</th>
                  <th className="w-28 px-3 py-3 font-medium">操作者</th>
                  <th className="px-3 py-3 font-medium">详情摘要</th>
                  <th className="w-20 px-4 py-3 text-right font-medium">核查</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200">
                {pageRows.map((item) => {
                  const badge = actionBadgeMeta(item.action);
                  const summary = formatMetadata(item.metadata);
                  return (
                    <tr
                      key={item.id}
                      onClick={() => { setSelected(item); setCopied(false); }}
                      className="cursor-pointer transition-colors hover:bg-slate-50/80"
                    >
                      <td className="whitespace-nowrap px-4 py-3 font-mono text-xs tabular-nums text-slate-600">
                        {formatDate(item.created_at)}
                      </td>
                      <td className="px-3 py-3">
                        <div className="flex flex-col items-start gap-1">
                          <StatusBadge variant={badge.variant} dot={badge.variant === "error"}>{badge.label}</StatusBadge>
                          <span className="max-w-full truncate font-mono text-xs font-medium text-slate-900" title={item.action}>
                            {item.action}
                          </span>
                        </div>
                      </td>
                      <td className="px-3 py-3 text-xs text-slate-700">
                        <span className="block truncate font-medium text-slate-800">{item.resource_type}</span>
                        <span className="font-mono text-slate-500">{shortId(item.resource_id)}</span>
                      </td>
                      <td className="px-3 py-3 font-mono text-xs text-slate-600" title={item.actor_id ?? ""}>
                        {shortId(item.actor_id)}
                      </td>
                      <td className="truncate px-3 py-3 text-xs text-slate-600" title={summary}>
                        {summary}
                      </td>
                      <td className="px-4 py-3 text-right">
                        <button
                          type="button"
                          onClick={(event) => {
                            event.stopPropagation();
                            setSelected(item);
                            setCopied(false);
                          }}
                          className="rounded-md px-2 py-1 text-xs font-medium text-brand-700 hover:bg-brand-50"
                        >
                          详情
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {totalPages > 1 ? (
            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 bg-slate-50/50 px-4 py-3 text-xs text-slate-600">
              <span className="tabular-nums">
                显示第 {safePage * PAGE_SIZE + 1}–{Math.min((safePage + 1) * PAGE_SIZE, filtered.length)} 条，共 {filtered.length} 条
              </span>
              <div className="flex items-center gap-2">
                <Button type="button" size="sm" variant="secondary" disabled={safePage === 0} onClick={() => setPage((p) => Math.max(0, p - 1))}>
                  上一页
                </Button>
                <Button type="button" size="sm" variant="secondary" disabled={safePage >= totalPages - 1} onClick={() => setPage((p) => Math.min(totalPages - 1, p + 1))}>
                  下一页
                </Button>
              </div>
            </div>
          ) : null}
        </section>
      )}

      <Drawer
        open={Boolean(selected)}
        title="审计事件详情"
        onClose={() => setSelected(null)}
        className="max-w-[32rem]"
      >
        {selected ? (
          <div className="space-y-5 p-4 sm:p-5">
            <div className="flex items-start justify-between gap-3 border-b border-slate-200 pb-4">
              <div className="min-w-0 space-y-1">
                <StatusBadge variant={actionBadgeMeta(selected.action).variant}>
                  {actionBadgeMeta(selected.action).label}
                </StatusBadge>
                <p className="break-all font-mono text-sm font-semibold text-slate-950">{selected.action}</p>
                <p className="font-mono text-xs text-slate-500">{formatDate(selected.created_at)}</p>
              </div>
              <Button type="button" size="sm" variant="secondary" onClick={() => void copySelectedJson()}>
                {copied ? "已复制" : "复制 JSON"}
              </Button>
            </div>
            <dl className="grid gap-3 rounded-lg border border-slate-200 bg-slate-50/70 p-3.5 text-xs">
              <div>
                <dt className="text-slate-500">事件 ID</dt>
                <dd className="mt-0.5 break-all font-mono text-slate-900">{selected.id}</dd>
              </div>
              <div>
                <dt className="text-slate-500">资源</dt>
                <dd className="mt-0.5 break-all font-mono text-slate-900">
                  {selected.resource_type} {selected.resource_id ? `· ${selected.resource_id}` : ""}
                </dd>
              </div>
              <div>
                <dt className="text-slate-500">操作者 ID</dt>
                <dd className="mt-0.5 break-all font-mono text-slate-900">{selected.actor_id || "system"}</dd>
              </div>
            </dl>
            <section className="space-y-2">
              <h3 className="text-xs font-medium text-slate-600">完整元数据（metadata）</h3>
              <pre className="app-scroller max-h-[26rem] overflow-auto rounded-lg border border-slate-200 bg-slate-50 p-3 font-mono text-xs leading-6 text-slate-800">
                <code>{JSON.stringify(selected.metadata ?? {}, null, 2)}</code>
              </pre>
            </section>
          </div>
        ) : null}
      </Drawer>
    </main>
  );
}
