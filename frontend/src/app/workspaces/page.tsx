"use client";

import { useState } from "react";
import { useAppSession } from "@/components/app-session-provider";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { PageHeader } from "@/components/ui/page-header";
import { SectionTabs } from "@/components/ui/section-tabs";
import { Skeleton } from "@/components/ui/skeleton";
import { TextInputDialog } from "@/components/ui/text-input-dialog";
import { FeedbackCasesPanel } from "@/features/settings/FeedbackCasesPanel";
import { WorkspaceMembersTab } from "@/features/settings/WorkspaceMembersTab";
import { createWorkspace, updateWorkspace } from "@/lib/api/domains/workspaces";
import type { Workspace } from "@/lib/api/types";

const roleLabel: Record<Workspace["current_user_role"], string> = {
  owner: "所有者",
  admin: "管理员",
  member: "成员",
  viewer: "只读",
  platform_admin: "平台管理员",
};

export default function WorkspacesPage() {
  const session = useAppSession();
  const [createOpen, setCreateOpen] = useState(false);
  const [renameOpen, setRenameOpen] = useState(false);
  const [activeTab, setActiveTab] = useState<"members" | "feedback">("members");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [dialogError, setDialogError] = useState("");
  const [notice, setNotice] = useState("");
  const current = session.currentWorkspace;
  const canManage = Boolean(current && (session.user?.role === "admin" || ["owner", "admin", "platform_admin"].includes(current.current_user_role)));

  function changeCreateDialog(open: boolean) {
    setDialogError("");
    setCreateOpen(open);
  }

  function changeRenameDialog(open: boolean) {
    setDialogError("");
    setRenameOpen(open);
  }

  async function create(name: string) {
    if (!session.token) return;
    setBusy(true);
    setDialogError("");
    try {
      const workspace = await createWorkspace(session.token, name);
      await session.refreshWorkspaces(workspace.id);
      changeCreateDialog(false);
      setNotice("工作区已创建。");
    } catch (reason) {
      setDialogError(reason instanceof Error ? reason.message : "工作区创建失败");
    } finally {
      setBusy(false);
    }
  }

  async function rename(name: string) {
    if (!session.token || !current) return;
    setBusy(true);
    setDialogError("");
    try {
      const workspace = await updateWorkspace(session.token, current.id, name);
      await session.refreshWorkspaces(workspace.id);
      changeRenameDialog(false);
      setNotice("工作区名称已保存。");
    } catch (reason) {
      setDialogError(reason instanceof Error ? reason.message : "工作区重命名失败");
    } finally {
      setBusy(false);
    }
  }

  if (session.status === "loading") return <main className="app-page"><Skeleton className="h-80 w-full rounded-lg" /></main>;
  if (session.status !== "authenticated" || !session.user) return <main className="app-page app-page--narrow"><PageHeader title="工作区" /><Alert variant="warning" className="mt-6">登录后才能访问工作区。</Alert></main>;

  return (
    <main className="app-page space-y-6">
      <PageHeader
        title="工作区"
        description="切换可访问的工作区，并在有权限时维护成员。"
        actions={!session.user.is_demo ? <Button type="button" size="sm" onClick={() => changeCreateDialog(true)}>新建工作区</Button> : undefined}
      />
      {session.user.is_demo ? <Alert variant="info">演示会话只显示预置的 VPN 工作区，不能创建或修改工作区和成员。</Alert> : null}
      {error ? <Alert variant="error">{error}</Alert> : null}
      {notice ? <Alert variant="success" dismissible>{notice}</Alert> : null}
      {session.workspaces.length === 0 ? <EmptyState title="尚无可访问工作区" description="创建工作区后，可以邀请成员并建立知识库。" iconType="database" /> : (
        <div className="grid gap-7 lg:grid-cols-[minmax(240px,0.36fr)_minmax(0,1fr)]">
          <section aria-label="工作区列表" className="overflow-hidden rounded-lg border border-slate-200 bg-white self-start">
            {session.workspaces.map((workspace) => {
              const selected = workspace.id === current?.id;
              return <button key={workspace.id} type="button" onClick={() => session.setCurrentWorkspaceId(workspace.id)} className={`flex w-full items-start justify-between gap-3 border-b border-slate-200 px-3.5 py-3 text-left transition-colors last:border-b-0 focus-visible:-outline-offset-2 ${selected ? "bg-brand-50" : "hover:bg-slate-50"}`}>
                <span className="min-w-0"><span className="block truncate text-sm font-medium text-slate-950">{workspace.name}</span><span className="mt-1 block text-xs text-slate-600">{workspace.workspace_type === "personal" ? "个人工作区" : "团队工作区"}</span></span>
                <span className="shrink-0 text-xs text-slate-500">{roleLabel[workspace.current_user_role]}</span>
              </button>;
            })}
          </section>
          {current ? <section className="min-w-0 space-y-5">
            <div className="flex flex-wrap items-start justify-between gap-4 border-b border-slate-200 pb-4">
              <div className="min-w-0"><h2 className="text-base font-semibold text-slate-950 [overflow-wrap:anywhere]">{current.name}</h2><p className="mt-1 text-xs text-slate-600">{current.workspace_type === "personal" ? "个人工作区" : "团队工作区"} · {roleLabel[current.current_user_role]}</p></div>
              {canManage && !session.user.is_demo ? <Button type="button" size="sm" variant="secondary" onClick={() => changeRenameDialog(true)}>重命名</Button> : null}
            </div>
            {!session.user.is_demo ? (
              <>
                <SectionTabs
                  label="工作区管理视图"
                  value={activeTab}
                  onChange={(value) => setActiveTab(value as "members" | "feedback")}
                  items={[
                    { id: "members", label: "成员管理" },
                    { id: "feedback", label: "反馈受理" },
                  ]}
                />
                {activeTab === "members" ? (
                  <WorkspaceMembersTab token={session.token} workspaceId={current.id} currentUserId={session.user.id} workspaceRole={current.current_user_role} workspaceType={current.workspace_type} onError={setError} onNotice={setNotice} />
                ) : session.token ? (
                  <FeedbackCasesPanel token={session.token} workspaceId={current.id} onError={setError} onNotice={setNotice} />
                ) : null}
              </>
            ) : null}
          </section> : null}
        </div>
      )}
      <TextInputDialog open={createOpen} title="新建工作区" label="工作区名称" maxLength={120} submitLabel="创建" busy={busy} error={createOpen ? dialogError : ""} onSubmit={(name) => void create(name)} onClose={() => changeCreateDialog(false)} />
      <TextInputDialog open={renameOpen} title="重命名工作区" label="工作区名称" initialValue={current?.name ?? ""} maxLength={120} submitLabel="保存" busy={busy} error={renameOpen ? dialogError : ""} onSubmit={(name) => void rename(name)} onClose={() => changeRenameDialog(false)} />
    </main>
  );
}
