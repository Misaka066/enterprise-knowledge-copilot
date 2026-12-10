"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  clearPrivateMemories,
  confirmMemory,
  deleteMemory,
  listMemories,
  rejectMemory,
} from "@/lib/api/domains/memories";
import type { Memory } from "@/lib/api/types";
import { useAppSession } from "@/components/app-session-provider";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { PageHeader } from "@/components/ui/page-header";
import { ListSkeleton } from "@/components/ui/skeleton";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { memoryTypeLabel, statusLabel } from "@/lib/status-labels";

type PendingAction =
  | { kind: "clear" }
  | { kind: "confirm"; item: Memory }
  | { kind: "reject"; item: Memory }
  | { kind: "delete"; item: Memory };

export default function MemoriesPage() {
  const session = useAppSession();
  const token = session.token;
  const workspaces = session.workspaces;
  const [items, setItems] = useState<Memory[]>([]);
  const workspaceId = session.currentWorkspaceId;
  const [error, setError] = useState("");
  const [confirmError, setConfirmError] = useState("");
  const [notice, setNotice] = useState("");
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState("");
  const [pendingAction, setPendingAction] = useState<PendingAction | null>(null);
  const requestId = useRef(0);

  const refresh = useCallback(async (id = workspaceId) => {
    const currentRequest = ++requestId.current;
    if (!token) {
      setItems([]);
      setLoading(false);
      return;
    }
    setLoading(true);
    setError("");
    try {
      const nextItems = await listMemories(token, id || undefined, "visible");
      if (requestId.current === currentRequest) setItems(nextItems);
    } catch (err) {
      if (requestId.current === currentRequest) {
        setError(err instanceof Error ? err.message : "无法加载记忆");
      }
    } finally {
      if (requestId.current === currentRequest) setLoading(false);
    }
  }, [token, workspaceId]);

  useEffect(() => {
    if (session.status === "authenticated") void refresh(workspaceId);
    else if (session.status !== "loading") setLoading(false);
    return () => {
      requestId.current += 1;
    };
  }, [refresh, session.status, workspaceId]);

  function canManage(item: Memory) {
    if (item.scope === "global_private") return true;
    const workspace = workspaces.find((candidate) => candidate.id === item.workspace_id);
    return workspace
      ? ["owner", "admin", "platform_admin"].includes(workspace.current_user_role)
      : false;
  }

  function changePendingAction(action: PendingAction | null) {
    setConfirmError("");
    setPendingAction(action);
  }

  async function runMemoryAction(
    memoryId: string,
    action: () => Promise<unknown>,
    successMessage: string,
  ) {
    setBusyId(memoryId);
    setConfirmError("");
    setNotice("");
    try {
      await action();
      setItems((current) => current.filter((item) => item.id !== memoryId));
      setNotice(successMessage);
      changePendingAction(null);
      await refresh();
    } catch (err) {
      setConfirmError(err instanceof Error ? err.message : "记忆操作失败");
    } finally {
      setBusyId("");
    }
  }

  async function handleClearPrivate() {
    setBusyId("clear-private");
    setConfirmError("");
    setNotice("");
    try {
      await clearPrivateMemories(token);
      setItems((current) => current.filter((item) => item.scope !== "global_private"));
      setNotice("个人记忆已清空。");
      changePendingAction(null);
      await refresh();
    } catch (err) {
      setConfirmError(err instanceof Error ? err.message : "清空个人记忆失败");
    } finally {
      setBusyId("");
    }
  }

  const privateCount = items.filter((item) => item.scope === "global_private").length;
  const privateItems = items.filter((item) => item.scope === "global_private");
  const workspaceItems = items.filter((item) => item.scope === "workspace_shared");
  const dialog = pendingAction?.kind === "clear"
    ? {
      title: "清空个人记忆",
      description: `将永久删除当前账户的 ${privateCount} 条个人记忆。此操作不可撤销。`,
      confirmLabel: "确认清空",
      busy: busyId === "clear-private",
      confirm: handleClearPrivate,
    }
    : pendingAction?.kind === "confirm"
      ? {
        title: "确认新的记忆",
        description: "确认后将以这条内容替换同一实体属性的当前记忆；其他项目和属性不受影响。",
        confirmLabel: "确认采用",
        busy: busyId === pendingAction.item.id,
        confirm: () => runMemoryAction(
          pendingAction.item.id,
          () => confirmMemory(token, pendingAction.item.id),
          "新的记忆已确认，旧值已保留为历史。",
        ),
      }
    : pendingAction?.kind === "reject"
      ? {
        title: "标记为错误记忆",
        description: "系统将删除这条记忆的原文，并保留不可逆指纹，防止相同内容被自动重新学习。",
        confirmLabel: "确认标记错误",
        busy: busyId === pendingAction.item.id,
        confirm: () => runMemoryAction(
          pendingAction.item.id,
          () => rejectMemory(token, pendingAction.item.id),
          "错误记忆已移除，并已阻止自动重新学习。",
        ),
      }
      : pendingAction?.kind === "delete"
        ? {
          title: "删除记忆",
          description: "这条记忆将被永久删除，但今后仍可通过明确输入重新学习。",
          confirmLabel: "确认删除",
          busy: busyId === pendingAction.item.id,
          confirm: () => runMemoryAction(
            pendingAction.item.id,
            () => deleteMemory(token, pendingAction.item.id),
            "记忆已删除。",
          ),
        }
        : null;

  return (
    <main className="app-page space-y-6">
      <PageHeader
        title="个人记忆"
        description="查看个人与当前工作区的已保存信息，并在需要时纠正内容。"
        actions={(
          !session.user?.is_demo ? <Button
            variant="secondary"
            size="sm"
            loading={busyId === "clear-private"}
            disabled={!token || privateCount === 0 || Boolean(busyId)}
            onClick={() => changePendingAction({ kind: "clear" })}
          >
            清空个人记忆
          </Button> : null
        )}
      />

      {session.user?.is_demo ? <Alert variant="info">演示会话不加载或修改个人记忆。这里保留只读空状态，避免演示数据跨会话留存。</Alert> : null}

      {error ? <Alert variant="error">{error}</Alert> : null}
      {notice ? <Alert variant="success" dismissible>{notice}</Alert> : null}

      <p className="text-sm text-slate-600 [overflow-wrap:anywhere]">当前显示个人全局记忆和 {session.currentWorkspace?.name ?? "当前工作区"} 的共享记忆。</p>

      {session.user?.is_demo ? <EmptyState title="演示会话不保存记忆" description="本次演示产生的数据会在会话结束后自动清理。" iconType="database" /> : loading ? <ListSkeleton /> : items.length === 0 ? (
        <EmptyState
          title="尚无可用记忆"
          description="系统只会保存稳定、明确且通过敏感信息检查的内容。"
          iconType="database"
        />
      ) : (
        <div className="space-y-6">
          {([ ["个人", privateItems], ["工作区", workspaceItems] ] as const).map(([group, groupItems]) => groupItems.length ? <section key={group} className="overflow-hidden rounded-lg border border-slate-200 bg-white">
            <h2 className="border-b border-slate-200 bg-slate-50/80 px-4 py-3 text-sm font-medium text-slate-950">{group}记忆</h2>
            {groupItems.map((item) => {
            const manageable = canManage(item);
            return (
              <article key={item.id} className="flex flex-col gap-4 border-t border-slate-200 px-4 py-4 first:border-t-0 sm:flex-row sm:items-start sm:px-5">
                <div className="min-w-0 flex-1 [overflow-wrap:anywhere]">
                  <div className="flex flex-wrap gap-2 text-xs text-slate-600">
                    <span>{item.scope === "global_private" ? "个人记忆" : "工作区共享"}</span>
                    <span>{memoryTypeLabel(item.memory_type)}</span>
                    <span>{item.status === "pending_conflict" ? "待确认冲突" : item.status === "scheduled" ? "待生效" : statusLabel(item.status)}</span>
                  </div>
                  {item.metadata?.entity ? <p className="mt-1 text-xs text-slate-600">{item.metadata.entity} · {item.metadata.attribute === "context" ? "项目背景" : item.metadata.attribute}</p> : null}
                  {item.metadata?.condition_label ? (
                    <p className="mt-1 text-xs text-slate-600">
                      适用条件：{item.metadata.condition_label}
                      {item.metadata.scope_kind === "temporary" ? "（临时覆盖）" : ""}
                      {item.metadata.excluded_conditions?.length ? ` · 排除：${item.metadata.excluded_conditions.join("、")}` : ""}
                    </p>
                  ) : item.metadata?.excluded_conditions?.length ? (
                    <p className="mt-1 text-xs text-slate-600">排除范围：{item.metadata.excluded_conditions.join("、")}</p>
                  ) : null}
                  <p className="mt-1 font-medium leading-6 text-slate-900">{item.value}</p>
                  {item.metadata?.evidence_quote ? <p className="mt-1 text-xs text-slate-500">原话依据：“{item.metadata.evidence_quote}”</p> : null}
                  {item.status === "pending_conflict" ? <p className="mt-1 text-xs text-amber-800">此内容尚未用于回答。当前值：{items.find((current) => current.status === "active" && current.scope === item.scope && current.workspace_id === item.workspace_id && current.memory_key === item.memory_key)?.value ?? "无可用值"}</p> : null}
                  <p className="mt-1 text-xs text-slate-600">
                    {item.metadata?.effective_from ? `生效：${new Date(item.metadata.effective_from).toLocaleDateString("zh-CN", { timeZone: "Asia/Shanghai" })} · ` : ""}
                    {item.expires_at ? `到期：${new Date(item.expires_at).toLocaleDateString("zh-CN", { timeZone: "Asia/Shanghai" })}` : "长期有效"}
                    {item.source_message_id ? " · 来源：聊天" : item.source_agent_run_id ? " · 来源：任务执行" : ""}
                  </p>
                </div>
                {manageable ? (
                  <div className="flex shrink-0 flex-wrap gap-2">
                    {item.status === "pending_conflict" ? <Button
                      size="sm"
                      disabled={Boolean(busyId)}
                      onClick={() => changePendingAction({ kind: "confirm", item })}
                    >确认新值</Button> : null}
                    <Button
                      size="sm"
                      variant="secondary"
                      loading={busyId === item.id}
                      disabled={Boolean(busyId)}
                      onClick={() => changePendingAction({ kind: "reject", item })}
                    >
                      标记错误
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={Boolean(busyId)}
                      onClick={() => changePendingAction({ kind: "delete", item })}
                    >
                      删除记忆
                    </Button>
                  </div>
                ) : (
                  <p className="shrink-0 text-xs text-slate-600">仅工作区管理员可修改</p>
                )}
              </article>
            );
          })}
          </section> : null)}
        </div>
      )}
      <ConfirmDialog
        open={Boolean(dialog)}
        title={dialog?.title ?? ""}
        description={dialog?.description ?? ""}
        confirmLabel={dialog?.confirmLabel ?? "确认"}
        busy={dialog?.busy}
        error={confirmError}
        onConfirm={() => { if (dialog) void dialog.confirm(); }}
        onClose={() => changePendingAction(null)}
      />
    </main>
  );
}
