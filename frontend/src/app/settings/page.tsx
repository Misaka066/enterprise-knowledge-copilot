"use client";

import { useState } from "react";
import { useAppSession } from "@/components/app-session-provider";
import { Alert } from "@/components/ui/alert";
import { HelpTip } from "@/components/ui/help-tip";
import { PageHeader } from "@/components/ui/page-header";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status-badge";
import { Switch } from "@/components/ui/toggle";
import { updateUserPreferences } from "@/lib/api/domains/preferences";

function remainingTime(value: string | null | undefined) {
  if (!value) return "";
  const minutes = Math.max(0, Math.ceil((new Date(value).getTime() - Date.now()) / 60_000));
  if (!minutes) return "演示会话即将结束";
  const hours = Math.floor(minutes / 60);
  return hours ? `演示会话剩余 ${hours} 小时 ${minutes % 60} 分钟` : `演示会话剩余 ${minutes} 分钟`;
}

export default function SettingsPage() {
  const session = useAppSession();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  async function setAlwaysShowHandling(alwaysShowHandling: boolean) {
    if (!session.token || saving) return;
    setSaving(true);
    setError("");
    try {
      await updateUserPreferences(session.token, { always_show_handling: alwaysShowHandling });
      await session.refreshPreferences();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "个人偏好保存失败");
    } finally {
      setSaving(false);
    }
  }

  if (session.status === "loading") {
    return <main className="app-page app-page--narrow"><Skeleton className="h-24 w-full rounded-lg" /></main>;
  }
  if (session.status !== "authenticated" || !session.user) {
    return <main className="app-page app-page--narrow"><PageHeader title="个人设置" /><Alert variant="warning" className="mt-6">登录后才能修改个人偏好。</Alert></main>;
  }

  const displayName = session.user.display_name || session.user.email;
  const roleLabel = session.user.is_demo ? "演示访客" : session.user.role === "admin" ? "平台管理员" : "普通成员";

  return (
    <main className="app-page app-page--narrow space-y-6">
      <PageHeader title="个人设置" description="管理当前账号概览与工作台个人偏好。" />
      {session.user.is_demo ? <Alert variant="info">{remainingTime(session.user.demo_session_expires_at)}。偏好会随本次演示会话自动删除。</Alert> : null}
      {error ? <Alert variant="error">{error}</Alert> : null}

      <section aria-labelledby="account-summary-heading" className="rounded-lg border border-slate-200 bg-white px-5 py-4">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="flex min-w-0 items-center gap-3">
            <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-brand-50 text-sm font-semibold text-brand-700">
              {displayName.slice(0, 1).toUpperCase()}
            </span>
            <div className="min-w-0">
              <h2 id="account-summary-heading" className="truncate text-sm font-semibold text-slate-950">{displayName}</h2>
              <p className="mt-0.5 truncate text-xs text-slate-500">{session.user.email}</p>
            </div>
          </div>
          <StatusBadge variant={session.user.is_demo ? "warning" : "neutral"} dot={false}>
            {roleLabel}
          </StatusBadge>
        </div>
      </section>

      <section aria-labelledby="workbench-prefs-heading" className="overflow-hidden rounded-lg border border-slate-200 bg-white">
        <div className="border-b border-slate-100 px-5 py-3.5">
          <h2 id="workbench-prefs-heading" className="text-sm font-semibold text-slate-950">工作台交互</h2>
        </div>
        <div className="flex items-start justify-between gap-6 px-5 py-4">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-1">
              <label htmlFor="pref-always-show-handling" className="cursor-pointer text-sm font-medium text-slate-950">
                始终显示处理方式选择器
              </label>
              <HelpTip
                label="始终显示处理方式选择器"
                content="开启后在输入栏常驻「自动 / 仅查资料 / 执行任务」分段开关，发送后自动恢复为自动模式；关闭时该切换收拢在工具菜单内。"
              />
            </div>
            <p className="mt-0.5 text-xs text-slate-500">
              在输入栏常驻「自动 / 仅查资料 / 执行任务」切换。
            </p>
          </div>
          <Switch
            id="pref-always-show-handling"
            label="始终显示处理方式选择器"
            className="mt-0.5"
            checked={Boolean(session.preferences?.always_show_handling)}
            disabled={saving}
            onChange={(event) => void setAlwaysShowHandling(event.target.checked)}
          />
        </div>
      </section>
    </main>
  );
}
