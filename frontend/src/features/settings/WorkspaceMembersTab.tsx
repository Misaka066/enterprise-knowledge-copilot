"use client";

import { type FormEvent, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useAppSession } from "@/components/app-session-provider";
import {
  listWorkspaceMembers,
  removeWorkspaceMember,
  transferWorkspaceOwnership,
  upsertWorkspaceMember,
} from "@/lib/api/domains/workspaces";
import type { Workspace, WorkspaceMember } from "@/lib/api/types";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Disclosure } from "@/components/ui/disclosure";
import { Input, Select } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";

const roleLabels: Record<WorkspaceMember["role"], string> = {
  owner: "所有者",
  admin: "管理员",
  member: "成员",
  viewer: "只读",
};

const assignableRoles = ["admin", "member", "viewer"] as const;

// upsert 端点沿用历史的裸错误码；在这里翻译成可读文案。
const memberErrorMessages: Record<string, string> = {
  personal_workspace_ownership_transfer_forbidden: "个人工作区不支持转移所有权。",
  workspace_owner_role_required: "工作区所有者的角色不能在此修改，请先转移所有权。",
  workspace_owner_transfer_required: "不能对工作区所有者执行该操作，请先转移所有权。",
  "User not found": "未找到该邮箱对应的用户，请让平台管理员先创建账号。",
  "Workspace not found": "工作区不存在或已被删除。",
};

function friendlyError(reason: unknown, fallback: string) {
  const message = reason instanceof Error ? reason.message : "";
  return memberErrorMessages[message] ?? (message || fallback);
}

type Props = {
  token: string;
  workspaceId: string;
  currentUserId: string;
  workspaceRole: Workspace["current_user_role"];
  workspaceType: Workspace["workspace_type"];
  onError: (message: string) => void;
  onNotice: (message: string) => void;
};

export function WorkspaceMembersTab({
  token,
  workspaceId,
  currentUserId,
  workspaceRole,
  workspaceType,
  onError,
  onNotice,
}: Props) {
  const queryClient = useQueryClient();
  const session = useAppSession();
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<(typeof assignableRoles)[number]>("member");
  const [adding, setAdding] = useState(false);
  const [busyMemberId, setBusyMemberId] = useState("");
  const [removeTarget, setRemoveTarget] = useState<WorkspaceMember | null>(null);
  const [removing, setRemoving] = useState(false);
  const [transferTarget, setTransferTarget] = useState<WorkspaceMember | null>(null);
  const [transferring, setTransferring] = useState(false);

  const membersQuery = useQuery({
    queryKey: ["workspace", "members", workspaceId],
    queryFn: () => listWorkspaceMembers(token, workspaceId),
    enabled: Boolean(token && workspaceId),
    retry: false,
  });
  const members = membersQuery.data ?? [];
  const canManage =
    workspaceRole === "platform_admin" || workspaceRole === "owner" || workspaceRole === "admin";
  // 所有权转移是唯一同时更新 owner_id 与成员角色的流程，仅所有者/平台管理员可用。
  const canTransfer =
    (workspaceRole === "platform_admin" || workspaceRole === "owner")
    && workspaceType !== "personal";

  async function refresh() {
    await queryClient.invalidateQueries({ queryKey: ["workspace", "members", workspaceId] });
  }

  async function handleAdd(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!email.trim() || adding) return;
    setAdding(true);
    try {
      const added = await upsertWorkspaceMember(token, workspaceId, { email: email.trim(), role });
      setEmail("");
      onNotice(`已添加成员 ${added.email}（${roleLabels[added.role]}）。`);
      onError("");
      await refresh();
    } catch (reason) {
      onError(friendlyError(reason, "成员添加失败"));
    } finally {
      setAdding(false);
    }
  }

  async function handleRoleChange(member: WorkspaceMember, nextRole: WorkspaceMember["role"]) {
    if (nextRole === member.role) return;
    setBusyMemberId(member.user_id);
    try {
      await upsertWorkspaceMember(token, workspaceId, { user_id: member.user_id, role: nextRole });
      onNotice(`已将 ${member.email} 的角色改为${roleLabels[nextRole]}。`);
      onError("");
      await refresh();
    } catch (reason) {
      onError(friendlyError(reason, "角色修改失败"));
    } finally {
      setBusyMemberId("");
    }
  }

  async function confirmRemove() {
    if (!removeTarget || removing) return;
    const leaving = removeTarget.user_id === currentUserId;
    setRemoving(true);
    try {
      await removeWorkspaceMember(token, workspaceId, removeTarget.user_id);
      setRemoveTarget(null);
      onError("");
      if (leaving) {
        onNotice("已退出该工作区。");
        // 退出后当前工作区不再可用，刷新会话以切换到剩余工作区。
        await session.refreshWorkspaces();
      } else {
        onNotice(`已移除成员 ${removeTarget.email}。`);
        await refresh();
      }
    } catch (reason) {
      onError(friendlyError(reason, leaving ? "退出工作区失败" : "成员移除失败"));
    } finally {
      setRemoving(false);
    }
  }

  async function confirmTransfer() {
    if (!transferTarget || transferring) return;
    setTransferring(true);
    try {
      await transferWorkspaceOwnership(token, workspaceId, transferTarget.user_id);
      setTransferTarget(null);
      onError("");
      onNotice(`已将工作区所有权转移给 ${transferTarget.email}。`);
      // 角色变化影响当前用户的 current_user_role，成员列表与会话都要刷新。
      await Promise.all([refresh(), session.refreshWorkspaces()]);
    } catch (reason) {
      onError(friendlyError(reason, "所有权转移失败"));
    } finally {
      setTransferring(false);
    }
  }

  if (membersQuery.isLoading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-56 w-full" />
      </div>
    );
  }
  if (membersQuery.error) {
    return (
      <Alert variant="error">
        {membersQuery.error instanceof Error ? membersQuery.error.message : "成员列表加载失败"}
      </Alert>
    );
  }

  const selfMember = members.find((item) => item.user_id === currentUserId) ?? null;

  return (
    <div className="space-y-6">
      {!canManage && (
        <Alert variant="info">您可以查看成员列表；添加或移除成员需要工作区 owner/admin 权限。</Alert>
      )}

      {canManage && (
        workspaceType === "personal" ? (
          <Disclosure variant="card" title="邀请协作者">
            <form onSubmit={handleAdd} className="flex flex-wrap items-end gap-3">
              <Input
                containerClassName="w-full sm:w-72"
                label="邮箱"
                type="email"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                placeholder="member@example.com"
                required
              />
              <Select
                containerClassName="w-full sm:w-36"
                label="角色"
                value={role}
                onChange={(event) => setRole(event.target.value as (typeof assignableRoles)[number])}
              >
                {assignableRoles.map((item) => (
                  <option key={item} value={item}>{roleLabels[item]}</option>
                ))}
              </Select>
              <Button type="submit" loading={adding}>添加成员</Button>
            </form>
          </Disclosure>
        ) : (
          <section aria-labelledby="add-member-heading" className="rounded-lg border border-slate-200 bg-white p-5">
            <h2 id="add-member-heading" className="text-base font-semibold text-slate-950">添加成员</h2>
            <p className="mt-1 text-sm text-slate-600">按邮箱添加已有平台账号；新账号请先联系平台管理员创建。</p>
            <form onSubmit={handleAdd} className="mt-4 flex flex-wrap items-end gap-3">
              <Input
                containerClassName="w-full sm:w-72"
                label="邮箱"
                type="email"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                placeholder="member@example.com"
                required
              />
              <Select
                containerClassName="w-full sm:w-36"
                label="角色"
                value={role}
                onChange={(event) => setRole(event.target.value as (typeof assignableRoles)[number])}
              >
                {assignableRoles.map((item) => (
                  <option key={item} value={item}>{roleLabels[item]}</option>
                ))}
              </Select>
              <Button type="submit" loading={adding}>添加成员</Button>
            </form>
          </section>
        )
      )}

      <section aria-labelledby="member-list-heading" className="overflow-hidden rounded-lg border border-slate-200 bg-white">
        <div className="flex items-center justify-between gap-3 border-b border-slate-200 p-5">
          <h2 id="member-list-heading" className="text-base font-semibold text-slate-950">
            成员列表（{members.length}）
          </h2>
          {selfMember && selfMember.role !== "owner" && (
            <Button type="button" variant="secondary" size="sm" onClick={() => setRemoveTarget(selfMember)}>
              退出工作区
            </Button>
          )}
        </div>
        <div className="divide-y divide-slate-200">
          {members.map((member) => {
            const isSelf = member.user_id === currentUserId;
            const manageable = canManage && member.role !== "owner";
            return (
              <div key={member.user_id} className="flex flex-wrap items-center justify-between gap-3 px-5 py-3 text-sm">
                <div className="min-w-0 flex-1">
                  <p className="truncate font-medium text-slate-900">
                    {member.display_name || member.email}
                    {isSelf ? "（我）" : ""}
                  </p>
                  <p className="truncate text-xs text-slate-600">{member.email}</p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {manageable ? (
                    <Select
                      aria-label={`${member.email} 的角色`}
                      containerClassName="w-28"
                      value={member.role}
                      disabled={busyMemberId === member.user_id}
                      onChange={(event) =>
                        void handleRoleChange(member, event.target.value as WorkspaceMember["role"])
                      }
                    >
                      {assignableRoles.map((item) => (
                        <option key={item} value={item}>{roleLabels[item]}</option>
                      ))}
                    </Select>
                  ) : (
                    <span className="text-slate-600">{roleLabels[member.role]}</span>
                  )}
                  {canTransfer && member.role !== "owner" && (
                    <Button type="button" variant="secondary" size="sm" onClick={() => setTransferTarget(member)}>
                      转为所有者
                    </Button>
                  )}
                  {manageable && !isSelf && (
                    <Button type="button" variant="secondary" size="sm" onClick={() => setRemoveTarget(member)}>
                      移除
                    </Button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      </section>

      <ConfirmDialog
        open={Boolean(transferTarget)}
        title="转移工作区所有权"
        description={`将把工作区所有权转移给 ${transferTarget?.email ?? ""}；原所有者会变为管理员。此操作会写入审计日志。`}
        confirmLabel="确认转移"
        busy={transferring}
        onConfirm={() => void confirmTransfer()}
        onClose={() => {
          if (!transferring) setTransferTarget(null);
        }}
      />

      <ConfirmDialog
        open={Boolean(removeTarget)}
        title={removeTarget?.user_id === currentUserId ? "退出工作区" : "移除成员"}
        description={
          removeTarget?.user_id === currentUserId
            ? "退出后将失去该工作区所有知识库的访问权限；如需重新加入，请联系工作区管理员。"
            : `移除 ${removeTarget?.email ?? ""} 后，对方将失去该工作区所有知识库的访问权限。`
        }
        confirmLabel={removeTarget?.user_id === currentUserId ? "确认退出" : "确认移除"}
        busy={removing}
        onConfirm={() => void confirmRemove()}
        onClose={() => {
          if (!removing) setRemoveTarget(null);
        }}
      />
    </div>
  );
}
