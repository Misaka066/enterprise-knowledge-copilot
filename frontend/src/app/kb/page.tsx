"use client";

import Link from "next/link";
import { FormEvent, useEffect, useId, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import {
  createKnowledgeBase,
  deleteKnowledgeBase,
  getKnowledgeBaseDeletionImpact,
  type KnowledgeBaseDeletionImpact,
  listKnowledgeBases,
  updateKnowledgeBase,
} from "@/lib/api/domains/knowledge-bases";
import type { KnowledgeBase } from "@/lib/api/types";
import { useAppSession } from "@/components/app-session-provider";
import { PageHeader } from "@/components/ui/page-header";
import { Input, Select, Textarea } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";
import { StatusBadge } from "@/components/ui/status-badge";
import { ListSkeleton } from "@/components/ui/skeleton";
import { EmptyState } from "@/components/ui/empty-state";
import { DropdownMenu, dropdownItemClassName } from "@/components/ui/dropdown-menu";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { ModalDialog } from "@/components/ui/modal-dialog";
import { TextInputDialog } from "@/components/ui/text-input-dialog";
import { IconButton } from "@/components/ui/icon";

const PAGE_SIZE = 20;
const KB_GRID_COLUMNS = "md:grid-cols-[minmax(0,1fr)_56px_72px_64px_120px_44px] xl:grid-cols-[minmax(0,1fr)_80px_100px_100px_136px_44px]";

const statusLabels: Record<string, string> = {
  active: "可用",
  processing: "处理中",
  failed: "异常",
  archived: "已归档",
};

const permissionLabels: Record<string, string> = {
  read: "只读",
  write: "可编辑",
  owner: "所有者",
};

function formatDate(value: string) {
  if (!value) return "暂无更新时间";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "暂无更新时间";
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

function formatExactDate(value: string) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

export default function KnowledgeBasePage() {
  const router = useRouter();
  const session = useAppSession();
  const [items, setItems] = useState<KnowledgeBase[]>([]);
  const [searchInput, setSearchInput] = useState("");
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState("");
  const [showCreate, setShowCreate] = useState(false);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [createError, setCreateError] = useState("");
  const [creating, setCreating] = useState(false);
  const [reloadCounter, setReloadCounter] = useState(0);
  const [renameTarget, setRenameTarget] = useState<KnowledgeBase | null>(null);
  const [renaming, setRenaming] = useState(false);
  const [renameError, setRenameError] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<KnowledgeBase | null>(null);
  const [deleteImpact, setDeleteImpact] = useState<KnowledgeBaseDeletionImpact | null>(null);
  const [deleteImpactError, setDeleteImpactError] = useState("");
  const [deleteError, setDeleteError] = useState("");
  const [deleting, setDeleting] = useState(false);
  const listRequestId = useRef(0);
  const isDemo = Boolean(session.user?.is_demo);

  useEffect(() => {
    const timeout = window.setTimeout(() => setQuery(searchInput.trim()), 300);
    return () => window.clearTimeout(timeout);
  }, [searchInput]);

  useEffect(() => {
    const currentRequest = ++listRequestId.current;
    if (session.status !== "authenticated" || !session.token) {
      setItems([]);
      setHasMore(false);
      setLoading(false);
      setLoadingMore(false);
      return;
    }

    let active = true;
    setLoading(true);
    setLoadingMore(false);
    setError("");
    void listKnowledgeBases(session.token, {
      q: query || undefined,
      workspaceId: session.currentWorkspaceId || undefined,
      status: statusFilter || undefined,
      limit: PAGE_SIZE,
      offset: 0,
    })
      .then((rows) => {
        if (!active || listRequestId.current !== currentRequest) return;
        setItems(rows);
        setHasMore(rows.length === PAGE_SIZE);
      })
      .catch((loadError) => {
        if (!active || listRequestId.current !== currentRequest) return;
        setError(loadError instanceof Error ? loadError.message : "知识库加载失败");
      })
      .finally(() => {
        if (active && listRequestId.current === currentRequest) setLoading(false);
      });

    return () => {
      active = false;
    };
  }, [query, reloadCounter, session.currentWorkspaceId, session.status, session.token, statusFilter]);

  async function loadMore() {
    if (!session.token || loadingMore) return;
    const currentRequest = listRequestId.current;
    setLoadingMore(true);
    setError("");
    try {
      const rows = await listKnowledgeBases(session.token, {
        q: query || undefined,
        workspaceId: session.currentWorkspaceId || undefined,
        status: statusFilter || undefined,
        limit: PAGE_SIZE,
        offset: items.length,
      });
      if (listRequestId.current !== currentRequest) return;
      setItems((current) => {
        const known = new Set(current.map((item) => item.id));
        return [...current, ...rows.filter((item) => !known.has(item.id))];
      });
      setHasMore(rows.length === PAGE_SIZE);
    } catch (loadError) {
      if (listRequestId.current !== currentRequest) return;
      setError(loadError instanceof Error ? loadError.message : "更多知识库加载失败");
    } finally {
      if (listRequestId.current === currentRequest) setLoadingMore(false);
    }
  }

  async function handleCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!session.token || isDemo || !name.trim()) return;
    setCreating(true);
    setCreateError("");
    try {
      const created = await createKnowledgeBase(session.token, {
        name: name.trim(),
        description: description.trim(),
        workspace_id: session.currentWorkspaceId || undefined,
      });
      // 首个 KB 会在后端隐式创建个人工作区；先刷新会话工作区列表，
      // 避免跳转后仍显示"没有可用工作区"。
      if (!session.currentWorkspaceId) await session.refreshWorkspaces();
      router.push(`/kb/${created.id}/documents`);
    } catch (createFailure) {
      setCreateError(createFailure instanceof Error ? createFailure.message : "知识库创建失败");
    } finally {
      setCreating(false);
    }
  }

  function openCreateDialog() {
    setName("");
    setDescription("");
    setCreateError("");
    setShowCreate(true);
  }

  function openRenameDialog(kb: KnowledgeBase) {
    setRenameTarget(kb);
    setRenameError("");
  }

  async function confirmRename(nextName: string) {
    if (!session.token || !renameTarget || renaming) return;
    if (nextName === renameTarget.name) {
      setRenameTarget(null);
      return;
    }
    setRenaming(true);
    setRenameError("");
    try {
      await updateKnowledgeBase(session.token, renameTarget.id, { name: nextName });
      setRenameTarget(null);
      setReloadCounter((current) => current + 1);
    } catch (renameFailure) {
      setRenameError(renameFailure instanceof Error ? renameFailure.message : "知识库重命名失败");
    } finally {
      setRenaming(false);
    }
  }

  async function handleArchiveToggle(kb: KnowledgeBase) {
    if (!session.token) return;
    const nextStatus = kb.status === "archived" ? "active" : "archived";
    try {
      await updateKnowledgeBase(session.token, kb.id, { status: nextStatus });
      setReloadCounter((current) => current + 1);
    } catch (archiveFailure) {
      setError(archiveFailure instanceof Error ? archiveFailure.message : "知识库状态更新失败");
    }
  }

  function openDeleteDialog(kb: KnowledgeBase) {
    setDeleteTarget(kb);
    setDeleteImpact(null);
    setDeleteImpactError("");
    setDeleteError("");
    if (!session.token) {
      setDeleteImpactError("当前登录状态已失效，请重新登录后重试。");
      return;
    }
    void getKnowledgeBaseDeletionImpact(session.token, kb.id)
      .then((impact) => setDeleteImpact(impact))
      .catch(() => {
        setDeleteImpact(null);
        setDeleteImpactError("无法统计删除影响，请关闭后重试。");
      });
  }

  async function confirmDelete() {
    if (!session.token || !deleteTarget || deleting) return;
    setDeleting(true);
    setDeleteError("");
    try {
      await deleteKnowledgeBase(session.token, deleteTarget.id);
      setDeleteTarget(null);
      setReloadCounter((current) => current + 1);
    } catch (deleteFailure) {
      setDeleteError(deleteFailure instanceof Error ? deleteFailure.message : "知识库删除失败");
    } finally {
      setDeleting(false);
    }
  }

  if (session.status === "anonymous" || session.status === "expired") {
    return (
      <main className="app-page app-page--narrow">
        <PageHeader title="知识库" />
        <Alert variant="warning" className="mt-6">
          您当前未登录，请先
          <Link href="/login?next=%2Fkb" className="mx-1 font-semibold text-brand-700 underline hover:text-brand-800">
            登录系统
          </Link>
          以查看有权限的知识库。
        </Alert>
      </main>
    );
  }

  const deleteBlocked = !deleteImpact
    || Boolean(deleteImpactError)
    || deleteImpact.active_agent_runs > 0
    || deleteImpact.unreconciled_external_writes > 0;

  return (
    <main className="app-page app-page--compact space-y-6">
      <PageHeader
        title="知识库"
        description={`管理 ${session.currentWorkspace?.name ?? "当前工作区"} 的资料、文档与访问范围。`}
        actions={
          !isDemo ? <Button type="button" onClick={openCreateDialog}>新建知识库</Button> : undefined
        }
      />

      {isDemo ? <Alert variant="info">演示会话只读使用预置 VPN 知识库，不能创建或修改知识库。</Alert> : null}

      <section aria-labelledby="kb-list-heading" className="space-y-4">
        <div className="flex flex-wrap items-end justify-between gap-3 rounded-lg border border-slate-200 bg-white p-4">
          <div className="flex flex-1 flex-wrap items-end gap-3">
            <Input
              label="搜索名称"
              type="search"
              containerClassName="w-full sm:w-64"
              value={searchInput}
              onChange={(event) => setSearchInput(event.target.value)}
              placeholder="输入知识库名称"
            />
            <Select
              label="状态"
              containerClassName="w-full sm:w-40"
              value={statusFilter}
              onChange={(event) => setStatusFilter(event.target.value)}
            >
              <option value="">全部状态</option>
              <option value="active">可用</option>
              <option value="processing">处理中</option>
              <option value="failed">异常</option>
              <option value="archived">已归档</option>
            </Select>
          </div>
          <div className="text-xs text-slate-500">
            <h2 id="kb-list-heading" className="sr-only">可访问的知识库</h2>
            共 {items.length} 个知识库
          </div>
        </div>

        {(session.error || error) && <Alert variant="error">{error || session.error}</Alert>}

        {session.status === "loading" || loading ? (
          <ListSkeleton />
        ) : items.length === 0 ? (
          <EmptyState
            title={!query && !statusFilter ? "暂无知识库" : "没有匹配的知识库"}
            description={!query && !statusFilter
              ? "创建第一个知识库并上传文档，即可开始带引用的问答。"
              : "请调整名称或状态筛选条件。"}
            iconType={!query && !statusFilter ? "folder" : "search"}
            action={!query && !statusFilter
              ? !isDemo ? <Button type="button" onClick={openCreateDialog}>新建知识库</Button> : undefined
              : undefined}
          />
        ) : (
          <div className="overflow-hidden rounded-lg border border-slate-200 bg-white">
            <div className={`hidden gap-3 border-b border-slate-200 bg-slate-50/90 px-5 py-3 text-xs font-medium text-slate-600 md:grid xl:gap-4 ${KB_GRID_COLUMNS}`}>
              <span>知识库</span>
              <span>文档</span>
              <span>状态</span>
              <span>权限</span>
              <span>更新时间</span>
              <span className="text-right">操作</span>
            </div>
            <div className="divide-y divide-slate-200">
              {items.map((kb) => (
                <article
                  key={kb.id}
                  className={`relative grid gap-3 px-4 py-4 transition-colors hover:bg-slate-50 md:items-center md:px-5 xl:gap-4 ${KB_GRID_COLUMNS}`}
                >
                  <div className="min-w-0">
                    <h3 className="text-sm font-semibold text-slate-950">
                      <Link
                        href={`/kb/${kb.id}/documents`}
                        className="block max-w-full truncate rounded-sm transition-colors hover:text-brand-700 hover:underline focus-visible:underline"
                      >
                        {kb.name}
                      </Link>
                    </h3>
                    <p className="mt-1 line-clamp-2 text-xs leading-5 text-slate-600 [overflow-wrap:anywhere]">
                      {kb.description || "暂无描述"}
                    </p>
                    <p className="mt-1 text-xs text-slate-600 md:hidden">
                      {kb.document_count} 份文档，{permissionLabels[kb.current_user_permission] || kb.current_user_permission}，{" "}
                      <time dateTime={kb.updated_at} title={formatExactDate(kb.updated_at)}>
                        {formatDate(kb.updated_at)}
                      </time>
                    </p>
                  </div>
                  <p className="hidden text-sm text-slate-800 md:block">{kb.document_count} 份</p>
                  <div><StatusBadge status={kb.status}>{statusLabels[kb.status] || kb.status}</StatusBadge></div>
                  <p className="hidden text-sm text-slate-700 md:block">{permissionLabels[kb.current_user_permission] || kb.current_user_permission}</p>
                  <time className="hidden text-xs text-slate-600 md:block" dateTime={kb.updated_at} title={formatExactDate(kb.updated_at)}>{formatDate(kb.updated_at)}</time>
                  <div className="flex items-center gap-2 md:justify-end">
                    <DropdownMenu ariaLabel={`${kb.name} 更多操作`} trigger={<IconButton label={`${kb.name} 更多操作`} icon="more" className="border border-slate-300 hover:border-slate-400" />}>
                        <Link role="menuitem" href={`/?kb=${kb.id}`} className={dropdownItemClassName}>在工作台提问</Link>
                        <Link role="menuitem" href={`/kb/${kb.id}/documents`} className={dropdownItemClassName}>查看文档</Link>
                        {kb.can_manage_members ? <Link role="menuitem" href={`/kb/${kb.id}/permissions`} className={dropdownItemClassName}>成员与权限</Link> : null}
                        {kb.enabled_tools.includes("retrieval_debug") ? <Link role="menuitem" href={`/debug?kb=${kb.id}`} className={dropdownItemClassName}>检索调试</Link> : null}
                        {kb.enabled_tools.includes("evaluation") ? <Link role="menuitem" href={`/eval?kb=${kb.id}`} className={dropdownItemClassName}>检索评测</Link> : null}
                        {kb.enabled_tools.includes("graph") ? <Link role="menuitem" href={`/kb/${kb.id}/graph`} className={dropdownItemClassName}>知识图谱</Link> : null}
                        {kb.current_user_permission === "write" || kb.current_user_permission === "owner" ? (
                          <>
                            <button type="button" role="menuitem" className={dropdownItemClassName} onClick={() => openRenameDialog(kb)}>重命名</button>
                            <button type="button" role="menuitem" className={dropdownItemClassName} onClick={() => void handleArchiveToggle(kb)}>
                              {kb.status === "archived" ? "恢复为可用" : "归档"}
                            </button>
                          </>
                        ) : null}
                        {kb.current_user_permission === "owner" ? (
                          <button type="button" role="menuitem" className={`${dropdownItemClassName} text-red-700 hover:text-red-800`} onClick={() => openDeleteDialog(kb)}>删除知识库</button>
                        ) : null}
                    </DropdownMenu>
                  </div>
                </article>
              ))}
            </div>
          </div>
        )}

        {hasMore && !loading && (
          <div className="flex justify-center pt-2">
            <Button type="button" variant="secondary" loading={loadingMore} onClick={() => void loadMore()}>
              加载更多
            </Button>
          </div>
        )}
      </section>

      <TextInputDialog
        open={Boolean(renameTarget)}
        title="重命名知识库"
        description="新名称会显示给当前工作区内有访问权限的成员。"
        label="知识库名称"
        initialValue={renameTarget?.name ?? ""}
        maxLength={120}
        submitLabel="保存名称"
        busy={renaming}
        error={renameError}
        onSubmit={(name) => void confirmRename(name)}
        onClose={() => {
          if (!renaming) setRenameTarget(null);
        }}
      />

      <CreateKnowledgeBaseDialog
        open={showCreate}
        workspaceName={session.currentWorkspace?.name ?? "当前工作区"}
        name={name}
        description={description}
        error={createError}
        busy={creating}
        onNameChange={setName}
        onDescriptionChange={setDescription}
        onSubmit={handleCreate}
        onClose={() => {
          if (!creating) setShowCreate(false);
        }}
      />

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title="删除知识库"
        description={
          <div className="space-y-2">
            <p>将永久删除「{deleteTarget?.name ?? ""}」及其全部关联数据，操作不可恢复：</p>
            {deleteImpactError ? (
              <p className="font-medium text-red-700">{deleteImpactError}</p>
            ) : deleteImpact ? (
              <ul className="list-disc pl-5">
                <li>{deleteImpact.documents} 份文档及解析内容</li>
                <li>{deleteImpact.conversations} 个会话及引用记录</li>
                <li>{deleteImpact.agent_runs} 个任务（含步骤、审批与外部写入追踪）</li>
                <li>{deleteImpact.service_tickets} 个服务工单记录</li>
              </ul>
            ) : (
              <p>正在统计将被删除的文档、会话、任务与工单数量…</p>
            )}
            {deleteImpact && deleteImpact.active_agent_runs > 0 ? (
              <p className="font-medium text-red-700">
                有 {deleteImpact.active_agent_runs} 个任务仍在进行中或等待审批，需先处理后才能删除。
              </p>
            ) : null}
            {deleteImpact && deleteImpact.unreconciled_external_writes > 0 ? (
              <p className="font-medium text-red-700">
                有 {deleteImpact.unreconciled_external_writes} 条外部写入尚未完成对账，需先对账后才能删除。
              </p>
            ) : null}
          </div>
        }
        confirmLabel="永久删除"
        requiredText={deleteTarget?.name}
        busy={deleting}
        error={deleteError}
        confirmDisabled={deleteBlocked}
        onConfirm={() => void confirmDelete()}
        onClose={() => {
          if (!deleting) {
            setDeleteError("");
            setDeleteTarget(null);
          }
        }}
      />
    </main>
  );
}

function CreateKnowledgeBaseDialog({
  open,
  workspaceName,
  name,
  description,
  error,
  busy,
  onNameChange,
  onDescriptionChange,
  onSubmit,
  onClose,
}: {
  open: boolean;
  workspaceName: string;
  name: string;
  description: string;
  error: string;
  busy: boolean;
  onNameChange: (value: string) => void;
  onDescriptionChange: (value: string) => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
  onClose: () => void;
}) {
  const titleId = useId();

  return (
    <ModalDialog open={open} busy={busy} labelledBy={titleId} onClose={onClose}>
      <form onSubmit={onSubmit} className="space-y-4 p-5 sm:p-6">
        <div>
          <h2 id={titleId} className="text-lg font-semibold text-slate-950">新建知识库</h2>
          <p className="mt-1 text-sm leading-6 text-slate-600">创建后进入文档页，上传资料并检查解析状态。</p>
        </div>
        <Input
          label="知识库名称"
          value={name}
          onChange={(event) => onNameChange(event.target.value)}
          placeholder="例如：财务报销规范"
          autoFocus
          required
          disabled={busy}
        />
        <p className="text-xs text-slate-600">所属工作区：{workspaceName}</p>
        <Textarea
          label="描述"
          value={description}
          onChange={(event) => onDescriptionChange(event.target.value)}
          placeholder="说明文档类型、适用团队或使用边界"
          rows={3}
          disabled={busy}
        />
        {error ? <Alert variant="error">{error}</Alert> : null}
        <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <Button type="button" variant="secondary" disabled={busy} onClick={onClose}>取消</Button>
          <Button type="submit" loading={busy} disabled={!name.trim()}>创建并上传文档</Button>
        </div>
      </form>
    </ModalDialog>
  );
}
