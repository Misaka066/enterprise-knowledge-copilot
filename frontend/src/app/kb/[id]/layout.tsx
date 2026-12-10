"use client";

import { useParams } from "next/navigation";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { Alert } from "@/components/ui/alert";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status-badge";
import { KbWorkspaceNav } from "@/components/kb-workspace-nav";
import { KbWorkspaceProvider } from "@/components/kb-workspace-context";
import { getKnowledgeBase } from "@/lib/api/domains/knowledge-bases";
import type { KnowledgeBase } from "@/lib/api/types";
import { rememberRecentKnowledgeBase } from "@/lib/recent-knowledge-bases";
import { statusLabel } from "@/lib/status-labels";
import { useAppSession } from "@/components/app-session-provider";

const permissionLabels: Record<string, string> = {
  read: "只读",
  write: "可编辑",
  owner: "所有者",
};

export default function KnowledgeBaseLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  const params = useParams<{ id: string }>();
  const { setCurrentWorkspaceId, token } = useAppSession();
  const [knowledgeBase, setKnowledgeBase] = useState<KnowledgeBase | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const requestId = useRef(0);
  const loadedKnowledgeBaseId = useRef("");

  const loadKnowledgeBase = useCallback(async (reset: boolean) => {
    const currentRequest = ++requestId.current;
    // finding-12: 响应式读 session token，session 过期后能感知并走登录重定向。
    if (reset) {
      loadedKnowledgeBaseId.current = "";
      setKnowledgeBase(null);
    }
    setError("");
    if (!token) {
      setLoading(false);
      return;
    }

    if (reset || loadedKnowledgeBaseId.current !== params.id) setLoading(true);
    try {
      const item = await getKnowledgeBase(token, params.id);
      if (requestId.current !== currentRequest) return;
      loadedKnowledgeBaseId.current = item.id;
      setKnowledgeBase(item);
      setCurrentWorkspaceId(item.workspace_id);
      rememberRecentKnowledgeBase(item.id);
    } catch (err) {
      if (requestId.current !== currentRequest) return;
      setError(err instanceof Error ? err.message : "知识库信息加载失败");
    } finally {
      if (requestId.current === currentRequest) setLoading(false);
    }
  }, [params.id, setCurrentWorkspaceId, token]);

  const refreshKnowledgeBase = useCallback(
    () => loadKnowledgeBase(false),
    [loadKnowledgeBase],
  );

  useEffect(() => {
    void loadKnowledgeBase(true);

    return () => {
      requestId.current += 1;
    };
  }, [loadKnowledgeBase]);

  return (
    <KbWorkspaceProvider value={{ knowledgeBase, loading, error, refreshKnowledgeBase }}>
      <div className="app-page space-y-6">
        {loading ? (
          <div className="space-y-3 border-b border-slate-200 pb-5">
            <Skeleton className="h-7 w-64" />
            <Skeleton className="h-5 w-44" />
            <Skeleton className="h-10 w-full max-w-xl" />
          </div>
        ) : knowledgeBase ? (
          <header className="space-y-5">
            <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
              <div className="min-w-0">
                <nav aria-label="面包屑" className="mb-2 flex min-w-0 items-center text-xs font-medium text-slate-500">
                  <Link href="/kb" className="shrink-0 hover:text-slate-950">知识库</Link>
                  <span className="mx-1.5 shrink-0 text-slate-300">/</span>
                  <span aria-current="page" className="min-w-0 truncate">{knowledgeBase.name}</span>
                </nav>
                <h1 className="truncate text-[22px] font-semibold leading-7 text-slate-950">{knowledgeBase.name}</h1>
                <p className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-sm text-slate-600">
                  <span>{knowledgeBase.document_count} 份文档</span>
                  <span>{permissionLabels[knowledgeBase.current_user_permission] ?? knowledgeBase.current_user_permission}</span>
                </p>
              </div>
              <StatusBadge className="shrink-0 self-start" status={knowledgeBase.status} dot={knowledgeBase.status !== "active"}>
                {knowledgeBase.status === "active" ? "可用" : statusLabel(knowledgeBase.status)}
              </StatusBadge>
            </div>
            <KbWorkspaceNav />
          </header>
        ) : error ? (
          <Alert variant="error">{error}</Alert>
        ) : (
          <Alert variant="warning">
            当前未登录，请先 <Link href={`/login?next=${encodeURIComponent(`/kb/${params.id}/documents`)}`} className="font-semibold underline">登录系统</Link>。
          </Alert>
        )}
        {children}
      </div>
    </KbWorkspaceProvider>
  );
}
