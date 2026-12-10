"use client";

import { useParams } from "next/navigation";

import Link from "next/link";
import { FormEvent, useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import {
  grantPermission,
  listPermissions,
  revokePermission,
} from "@/lib/api/domains/knowledge-bases";
import { listWorkspaceMembers } from "@/lib/api/domains/workspaces";
import type { Permission, WorkspaceMember } from "@/lib/api/types";
import { useAppSession } from "@/components/app-session-provider";
import { useKbWorkspace } from "@/components/kb-workspace-context";
import { Select } from "@/components/ui/input";
import { Button, ButtonLink } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";
import { ListSkeleton } from "@/components/ui/skeleton";
import { EmptyState } from "@/components/ui/empty-state";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { ModalDialog } from "@/components/ui/modal-dialog";
import { Checkbox } from "@/components/ui/toggle";

type Level = "read" | "write" | "owner";
type PendingAction =
  | { kind: "update"; permission: Permission; level: Level; canConsumeAi: boolean }
  | { kind: "revoke"; permission: Permission };

const levelLabels: Record<Level, string> = {
  read: "只读",
  write: "读写",
  owner: "所有者",
};

export default function PermissionsPage() {
  const params = useParams<{ id: string }>();
  const kbId = params.id;
  const session = useAppSession();
  const { knowledgeBase, loading: kbLoading } = useKbWorkspace();
  const token = session.token;
  const workspaceId = knowledgeBase?.workspace_id ?? "";
  const canManageMembers = Boolean(knowledgeBase?.can_manage_members);
  const [permissions, setPermissions] = useState<Permission[]>([]);
  const [members, setMembers] = useState<WorkspaceMember[]>([]);
  const [userId, setUserId] = useState("");
  const [level, setLevel] = useState<Level>("read");
  const [consumeAi, setConsumeAi] = useState(false);
  const [levelDrafts, setLevelDrafts] = useState<Record<string, Level>>({});
  const [consumeDrafts, setConsumeDrafts] = useState<Record<string, boolean>>({});
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [pendingAction, setPendingAction] = useState<PendingAction | null>(null);
  const [confirmationError, setConfirmationError] = useState("");
  const [addOpen, setAddOpen] = useState(false);
  const [addError, setAddError] = useState("");
  const loadRequestId = useRef(0);
  const mutationRequestId = useRef(0);

  const load = useCallback(async (nextToken = token, nextWorkspaceId = workspaceId) => {
    const currentRequest = ++loadRequestId.current;
    if (!nextToken || !nextWorkspaceId || !canManageMembers) {
      if (loadRequestId.current === currentRequest) setLoading(false);
      return;
    }
    setError("");
    setLoading(true);
    try {
      const [nextPermissions, nextMembers] = await Promise.all([
        listPermissions(nextToken, kbId),
        listWorkspaceMembers(nextToken, nextWorkspaceId),
      ]);
      if (loadRequestId.current !== currentRequest) return;
      setPermissions(nextPermissions);
      setMembers(nextMembers);
      setLevelDrafts(Object.fromEntries(nextPermissions.map((item) => [item.user_id, item.level as Level])));
      setConsumeDrafts(Object.fromEntries(nextPermissions.map((item) => [item.user_id, item.can_consume_ai])));
      setUserId("");
      setConsumeAi(false);
    } catch (err) {
      if (loadRequestId.current === currentRequest) {
        setError(err instanceof Error ? err.message : "权限加载失败");
      }
    } finally {
      if (loadRequestId.current === currentRequest) setLoading(false);
    }
  }, [canManageMembers, kbId, token, workspaceId]);

  useEffect(() => {
    loadRequestId.current += 1;
    mutationRequestId.current += 1;
    setPermissions([]);
    setMembers([]);
    setUserId("");
    setError("");
    setNotice("");
    setBusyId("");
    if (canManageMembers) void load(token, workspaceId);
    else setLoading(false);
    return () => {
      loadRequestId.current += 1;
      mutationRequestId.current += 1;
    };
  }, [canManageMembers, load, token, workspaceId]);

  function openAddDialog() {
    setAddError("");
    setAddOpen(true);
  }

  function openConfirmation(action: PendingAction) {
    setConfirmationError("");
    setPendingAction(action);
  }

  async function handleGrant(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!userId) return;
    const currentRequest = ++mutationRequestId.current;
    setBusyId("grant");
    setAddError("");
    setNotice("");
    try {
      await grantPermission(token, kbId, { user_id: userId, level, can_consume_ai: consumeAi });
      if (mutationRequestId.current !== currentRequest) return;
      await load(token, workspaceId);
      if (mutationRequestId.current === currentRequest) {
        setNotice("权限已保存");
        setAddOpen(false);
      }
    } catch (err) {
      if (mutationRequestId.current === currentRequest) {
        setAddError(err instanceof Error ? err.message : "权限保存失败");
      }
    } finally {
      if (mutationRequestId.current === currentRequest) setBusyId("");
    }
  }

  async function handleRevoke(nextUserId: string) {
    const currentRequest = ++mutationRequestId.current;
    setBusyId(nextUserId);
    setNotice("");
    try {
      await revokePermission(token, kbId, nextUserId);
      if (mutationRequestId.current !== currentRequest) return;
      setPermissions((current) => current.filter((item) => item.user_id !== nextUserId));
      setNotice("权限已撤销");
      return true;
    } catch (err) {
      if (mutationRequestId.current === currentRequest) {
        setConfirmationError(err instanceof Error ? err.message : "权限撤销失败");
      }
      return false;
    } finally {
      if (mutationRequestId.current === currentRequest) setBusyId("");
    }
  }

  async function handleUpdate(nextUserId: string, nextLevel: Level, nextConsumeAi: boolean) {
    const currentRequest = ++mutationRequestId.current;
    setBusyId(nextUserId);
    setNotice("");
    try {
      await grantPermission(token, kbId, { user_id: nextUserId, level: nextLevel, can_consume_ai: nextConsumeAi });
      if (mutationRequestId.current !== currentRequest) return false;
      setPermissions((current) => current.map((item) => item.user_id === nextUserId ? { ...item, level: nextLevel, can_consume_ai: nextConsumeAi } : item));
      setLevelDrafts((current) => ({ ...current, [nextUserId]: nextLevel }));
      setConsumeDrafts((current) => ({ ...current, [nextUserId]: nextConsumeAi }));
      setNotice("权限级别已更新");
      return true;
    } catch (err) {
      if (mutationRequestId.current === currentRequest) {
        setConfirmationError(err instanceof Error ? err.message : "权限更新失败");
      }
      return false;
    } finally {
      if (mutationRequestId.current === currentRequest) setBusyId("");
    }
  }

  async function confirmPendingAction() {
    if (!pendingAction) return;
    setConfirmationError("");
    const succeeded = pendingAction.kind === "revoke"
      ? await handleRevoke(pendingAction.permission.user_id)
      : await handleUpdate(
        pendingAction.permission.user_id,
        pendingAction.level,
        pendingAction.canConsumeAi,
      );
    if (succeeded) setPendingAction(null);
  }

  const grantedIds = useMemo(
    () => new Set(permissions.map((item) => item.user_id)),
    [permissions],
  );
  const candidates = useMemo(
    () => members.filter((item) => !grantedIds.has(item.user_id)),
    [grantedIds, members],
  );
  const ownerCount = permissions.filter((item) => item.level === "owner").length;
  const confirmation = pendingAction?.kind === "revoke"
    ? {
      title: "撤销知识库权限",
      description: `${pendingAction.permission.email} 将无法再通过这条授权访问当前知识库。`,
      label: "确认撤销权限",
    }
    : pendingAction?.kind === "update"
      ? {
        title: "修改知识库权限",
        description: `将 ${pendingAction.permission.email} 的权限调整为“${levelLabels[pendingAction.level]}”，AI 消费权限为“${pendingAction.canConsumeAi ? "允许" : "不允许"}”。`,
        label: "确认保存权限",
      }
      : null;

  if (!token) {
    return (
      <main className="space-y-6">
        <h2 className="text-lg font-semibold text-slate-950">成员</h2>
        <Alert variant="warning" className="mt-6">
          您当前未登录，请先
          <Link href="/login" className="mx-1 font-semibold text-brand-600 underline hover:text-brand-700">
            登录系统
          </Link>
          以查看和管理权限。
        </Alert>
      </main>
    );
  }

  if (session.user?.is_demo) {
    return (
      <main className="space-y-6">
        <h2 className="text-base font-semibold text-slate-950">成员</h2>
        <Alert variant="error">403 权限不足。演示会话不能查看或修改知识库成员。</Alert>
      </main>
    );
  }

  if (kbLoading || !knowledgeBase) {
    return <main className="space-y-5"><ListSkeleton /></main>;
  }

  if (!canManageMembers) {
    return (
      <main className="app-page--narrow space-y-4">
        <Alert variant="error">403 权限不足。你无权管理当前知识库成员。</Alert>
      </main>
    );
  }

  return (
    <main className="space-y-5">
      <div className="flex flex-col gap-4 border-b border-slate-200 pb-5 sm:flex-row sm:items-start sm:justify-between">
        <div><h2 className="text-lg font-semibold text-slate-950">成员</h2><p className="mt-1 text-sm text-slate-600">管理用户在此知识库中的读取、编辑、AI 消费和所有者权限。</p></div>
        <div className="flex flex-wrap gap-2">
          {session.user?.role === "admin" ? <ButtonLink href="/admin/users" variant="secondary" size="sm">管理平台用户</ButtonLink> : null}
          <Button type="button" size="sm" onClick={openAddDialog}>添加成员</Button>
        </div>
      </div>

      {error && (
        <Alert variant="error">
          {error}
        </Alert>
      )}
      {notice && (
        <Alert variant="success" dismissible>
          {notice}
        </Alert>
      )}

      {loading ? <ListSkeleton /> : permissions.length === 0 ? (
        <EmptyState title="暂无授权记录" description="通过“添加成员”把工作区成员加入当前知识库。" iconType="users" action={<Button type="button" onClick={openAddDialog}>添加成员</Button>} />
      ) : (
        <div className="app-scroller overflow-x-auto rounded-lg border border-slate-200 bg-white">
          <table className="min-w-[54rem] w-full text-left text-sm">
            <thead className="bg-slate-50 text-xs font-medium text-slate-600"><tr><th className="px-4 py-3">成员</th><th className="px-4 py-3">当前权限</th><th className="px-4 py-3">AI 消费</th><th className="px-4 py-3">调整权限</th><th className="px-4 py-3 text-right">操作</th></tr></thead>
            <tbody className="divide-y divide-slate-200">
              {permissions.map((item) => {
                const isLastOwner = item.level === "owner" && ownerCount === 1;
                const levelDraft = levelDrafts[item.user_id] ?? (item.level as Level);
                const consumeDraft = consumeDrafts[item.user_id] ?? item.can_consume_ai;
                const dirty = levelDraft !== item.level || consumeDraft !== item.can_consume_ai;
                return <tr key={item.user_id}>
                  <td className="px-4 py-3"><p className="font-medium text-slate-950">{item.display_name || item.email}</p><p className="mt-1 text-xs text-slate-600">{item.email}</p>{isLastOwner ? <p className="mt-1 text-xs text-amber-700">唯一所有者</p> : null}</td>
                  <td className="px-4 py-3 text-slate-700">{levelLabels[item.level as Level]}</td>
                  <td className="px-4 py-3">
                    <label className="inline-flex min-h-9 cursor-pointer items-center gap-2 text-sm text-slate-700">
                      <Checkbox
                        checked={consumeDraft}
                        disabled={busyId === item.user_id}
                        onChange={(event) => setConsumeDrafts((current) => ({ ...current, [item.user_id]: event.target.checked }))}
                      />
                      允许
                    </label>
                  </td>
                  <td className="px-4 py-3"><div className="flex items-center gap-2"><Select aria-label={`设置 ${item.email} 的知识库权限`} value={levelDraft} disabled={busyId === item.user_id || isLastOwner} onChange={(event) => setLevelDrafts((current) => ({ ...current, [item.user_id]: event.target.value as Level }))}><option value="read">只读</option><option value="write">读写</option><option value="owner">所有者</option></Select><Button type="button" size="sm" variant="secondary" disabled={busyId === item.user_id || isLastOwner || !dirty} onClick={() => openConfirmation({ kind: "update", permission: item, level: levelDraft, canConsumeAi: consumeDraft })}>保存</Button></div></td>
                  <td className="px-4 py-3 text-right"><Button variant="danger-ghost" size="sm" onClick={() => openConfirmation({ kind: "revoke", permission: item })} loading={busyId === item.user_id} disabled={isLastOwner} title={isLastOwner ? "知识库必须保留至少一名所有者" : undefined}>移除</Button></td>
                </tr>;
              })}
            </tbody>
          </table>
        </div>
      )}

      <AddMemberDialog
        open={addOpen}
        candidates={candidates}
        userId={userId}
        level={level}
        consumeAi={consumeAi}
        busy={busyId === "grant"}
        error={addError}
        onUserChange={setUserId}
        onLevelChange={setLevel}
        onConsumeAiChange={setConsumeAi}
        onSubmit={handleGrant}
        onClose={() => {
          if (busyId !== "grant") {
            setAddError("");
            setAddOpen(false);
          }
        }}
      />
      <ConfirmDialog
        open={Boolean(confirmation)}
        title={confirmation?.title ?? ""}
        description={confirmation?.description ?? ""}
        confirmLabel={confirmation?.label ?? "确认"}
        busy={Boolean(busyId)}
        error={confirmationError}
        onConfirm={() => void confirmPendingAction()}
        onClose={() => { setConfirmationError(""); setPendingAction(null); }}
      />
    </main>
  );
}

function AddMemberDialog({
  open,
  candidates,
  userId,
  level,
  consumeAi,
  busy,
  error,
  onUserChange,
  onLevelChange,
  onConsumeAiChange,
  onSubmit,
  onClose,
}: {
  open: boolean;
  candidates: WorkspaceMember[];
  userId: string;
  level: Level;
  consumeAi: boolean;
  busy: boolean;
  error: string;
  onUserChange: (userId: string) => void;
  onLevelChange: (level: Level) => void;
  onConsumeAiChange: (value: boolean) => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
  onClose: () => void;
}) {
  const titleId = useId();

  return <ModalDialog open={open} busy={busy} labelledBy={titleId} onClose={onClose}>
    <form onSubmit={onSubmit} className="space-y-4 p-5 sm:p-6">
      <div><h2 id={titleId} className="text-lg font-semibold text-slate-950">添加成员</h2><p className="mt-1 text-sm leading-6 text-slate-600">从当前工作区选择成员并设置知识库权限。</p></div>
      {candidates.length ? <><Select label="工作区成员" value={userId} onChange={(event) => onUserChange(event.target.value)} disabled={busy}><option value="">请选择成员</option>{candidates.map((item) => <option key={item.user_id} value={item.user_id}>{item.display_name ? `${item.display_name} (${item.email})` : item.email}</option>)}</Select><Select label="权限级别" value={level} onChange={(event) => onLevelChange(event.target.value as Level)} disabled={busy}><option value="read">只读</option><option value="write">读写</option><option value="owner">所有者</option></Select><label className="inline-flex min-h-9 cursor-pointer items-center gap-2 text-sm text-slate-700"><Checkbox checked={consumeAi} disabled={busy} onChange={(event) => onConsumeAiChange(event.target.checked)} />允许 AI 消费</label></> : <Alert variant="info">当前工作区没有可添加的成员。</Alert>}
      {error ? <Alert variant="error" className="[overflow-wrap:anywhere]">{error}</Alert> : null}
      <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end"><Button type="button" variant="secondary" disabled={busy} onClick={onClose}>取消</Button><Button type="submit" loading={busy} disabled={!userId || !candidates.length}>保存权限</Button></div>
    </form>
  </ModalDialog>;
}
