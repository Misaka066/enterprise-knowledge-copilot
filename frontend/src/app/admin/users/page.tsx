"use client";

import { FormEvent, useCallback, useEffect, useMemo, useState } from "react";
import {
  createUser,
  deactivateUser,
  listUsers,
  resetUserPassword,
  updateUser,
  updateUserBudget,
} from "@/lib/api/domains/auth";
import type { User } from "@/lib/api/types";
import { useAppSession } from "@/components/app-session-provider";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { Input, Select } from "@/components/ui/input";
import { ModalDialog } from "@/components/ui/modal-dialog";
import { PageHeader } from "@/components/ui/page-header";
import { ListSkeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status-badge";

const PASSWORD_MIN_LENGTH = 12;
const PASSWORD_MAX_LENGTH = 128;

function validPassword(value: string) {
  return value.length >= PASSWORD_MIN_LENGTH && value.length <= PASSWORD_MAX_LENGTH;
}

export default function UsersAdminPage() {
  const session = useAppSession();
  const token = session.token;
  const [users, setUsers] = useState<User[]>([]);
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("active");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [dialogError, setDialogError] = useState("");
  const [notice, setNotice] = useState("");
  const [createOpen, setCreateOpen] = useState(false);
  const [createBusy, setCreateBusy] = useState(false);
  const [createEmail, setCreateEmail] = useState("");
  const [createName, setCreateName] = useState("");
  const [createPassword, setCreatePassword] = useState("");
  const [createRole, setCreateRole] = useState<User["role"]>("user");
  const [busyId, setBusyId] = useState("");
  const [budgetDrafts, setBudgetDrafts] = useState<Record<string, string>>({});
  const [resetTarget, setResetTarget] = useState<User | null>(null);
  const [resetPassword, setResetPassword] = useState("");
  const [pendingDeactivate, setPendingDeactivate] = useState<User | null>(null);

  const load = useCallback(async () => {
    if (!token) { setLoading(false); return; }
    setLoading(true);
    try {
      const items = await listUsers(token);
      setUsers(items);
      setBudgetDrafts(Object.fromEntries(items.map((item) => [item.id, item.daily_budget_override == null ? "" : String(item.daily_budget_override)])));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "用户加载失败");
    } finally {
      setLoading(false);
    }
  }, [token]);

  useEffect(() => {
    if (session.status === "authenticated" && session.user?.role === "admin" && !session.user.is_demo) void load();
    else if (session.status !== "loading") setLoading(false);
  }, [load, session.status, session.user]);

  const visibleUsers = useMemo(() => users.filter((item) => {
    const matchesQuery = !query.trim() || `${item.email} ${item.display_name}`.toLowerCase().includes(query.trim().toLowerCase());
    const matchesStatus = statusFilter === "all" || (statusFilter === "active" ? item.is_active : !item.is_active);
    return matchesQuery && matchesStatus;
  }), [query, statusFilter, users]);

  function changeCreateDialog(open: boolean) {
    setDialogError("");
    setCreateOpen(open);
  }

  function changeResetDialog(target: User | null) {
    setDialogError("");
    setResetPassword("");
    setResetTarget(target);
  }

  function changeStatusDialog(target: User | null) {
    setDialogError("");
    setPendingDeactivate(target);
  }

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || !createEmail.trim() || !validPassword(createPassword)) return;
    setCreateBusy(true);
    setDialogError("");
    try {
      const created = await createUser(token, { email: createEmail.trim(), password: createPassword, display_name: createName.trim(), role: createRole });
      setUsers((current) => [created, ...current]);
      setBudgetDrafts((current) => ({ ...current, [created.id]: "" }));
      setCreateEmail(""); setCreateName(""); setCreatePassword(""); setCreateRole("user");
      changeCreateDialog(false); setNotice("用户已创建。");
    } catch (reason) {
      setDialogError(reason instanceof Error ? reason.message : "用户创建失败");
    } finally { setCreateBusy(false); }
  }

  async function saveRole(user: User, role: User["role"]) {
    if (!token || user.role === role) return;
    setBusyId(user.id); setError("");
    try {
      const updated = await updateUser(token, user.id, { role });
      setUsers((current) => current.map((item) => item.id === updated.id ? updated : item));
      setNotice("用户角色已保存。");
    } catch (reason) { setError(reason instanceof Error ? reason.message : "角色更新失败"); }
    finally { setBusyId(""); }
  }

  async function saveBudget(user: User) {
    if (!token) return;
    const raw = budgetDrafts[user.id] ?? "";
    const value = raw.trim() === "" ? null : Number(raw);
    if (value !== null && (!Number.isFinite(value) || value < 0)) { setError("预算覆盖必须是大于或等于 0 的数字。"); return; }
    setBusyId(user.id); setError("");
    try {
      const updated = await updateUserBudget(token, user.id, value);
      setUsers((current) => current.map((item) => item.id === updated.id ? updated : item));
      setNotice("用户预算覆盖已保存。");
    } catch (reason) { setError(reason instanceof Error ? reason.message : "预算覆盖保存失败"); }
    finally { setBusyId(""); }
  }

  async function confirmDeactivate() {
    if (!pendingDeactivate || !token) return;
    setBusyId(pendingDeactivate.id); setDialogError("");
    try {
      const updated = pendingDeactivate.is_active ? await deactivateUser(token, pendingDeactivate.id) : await updateUser(token, pendingDeactivate.id, { is_active: true });
      setUsers((current) => current.map((item) => item.id === updated.id ? updated : item));
      setNotice(updated.is_active ? "用户已启用。" : "用户已停用。");
      changeStatusDialog(null);
    } catch (reason) { setDialogError(reason instanceof Error ? reason.message : "用户状态更新失败"); }
    finally { setBusyId(""); }
  }

  async function confirmReset(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!resetTarget || !token || !validPassword(resetPassword)) return;
    setBusyId(resetTarget.id); setDialogError("");
    try {
      const updated = await resetUserPassword(token, resetTarget.id, resetPassword);
      setUsers((current) => current.map((item) => item.id === updated.id ? updated : item));
      changeResetDialog(null); setNotice("密码已重置，旧登录凭据已撤销。");
    } catch (reason) { setDialogError(reason instanceof Error ? reason.message : "密码重置失败"); }
    finally { setBusyId(""); }
  }

  if (session.status === "loading") return <main className="app-page"><ListSkeleton /></main>;
  if (session.status !== "authenticated" || session.user?.role !== "admin" || session.user.is_demo) return <main className="app-page app-page--narrow"><Alert variant="error">403 权限不足。用户管理只对平台管理员开放。</Alert></main>;

  const activeCount = users.filter((item) => item.is_active).length;
  const inactiveCount = users.length - activeCount;

  return (
    <main className="app-page space-y-5">
      <PageHeader title="用户管理" description="维护登录账户、角色、状态和单用户费用上限。" actions={<Button type="button" size="sm" onClick={() => changeCreateDialog(true)}>创建用户</Button>} />
      {error ? <Alert variant="error">{error}</Alert> : null}
      {notice ? <Alert variant="success" dismissible>{notice}</Alert> : null}
      <div className="flex flex-wrap items-end justify-between gap-3 rounded-lg border border-slate-200 bg-white p-4">
        <div className="flex flex-wrap items-end gap-3">
          <div className="w-full sm:w-64">
            <Input label="搜索用户" type="search" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="邮箱或显示名称" />
          </div>
          <div className="w-32">
            <Select label="状态" value={statusFilter} onChange={(event) => setStatusFilter(event.target.value)}><option value="all">全部</option><option value="active">启用</option><option value="inactive">停用</option></Select>
          </div>
          <Button type="button" variant="secondary" onClick={() => void load()} disabled={loading}>刷新</Button>
        </div>
        {!loading ? (
          <p className="pb-2 text-xs tabular-nums text-slate-500">
            显示 {visibleUsers.length} / 共 {users.length} 位用户（启用 {activeCount} · 停用 {inactiveCount}）
          </p>
        ) : null}
      </div>
      {loading ? <ListSkeleton /> : visibleUsers.length === 0 ? <EmptyState title="没有匹配的用户" description="调整搜索或状态筛选后重试。" iconType="users" /> : (
        <section
          role="region"
          aria-label="用户列表"
          tabIndex={0}
          className="app-scroller overflow-x-auto rounded-lg border border-slate-200 bg-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500/30"
        >
          <table className="w-full min-w-[860px] border-separate border-spacing-0 text-left text-sm">
            <thead className="sticky top-0 z-10 bg-slate-50/95 text-xs text-slate-600">
              <tr>
                <th scope="col" className="border-b border-slate-200 px-4 py-3 font-medium">用户</th>
                <th scope="col" className="border-b border-slate-200 px-3 py-3 font-medium">角色</th>
                <th scope="col" className="border-b border-slate-200 px-3 py-3 font-medium">状态</th>
                <th scope="col" className="border-b border-slate-200 px-3 py-3 font-medium">日预算覆盖（USD）</th>
                <th scope="col" className="border-b border-slate-200 px-4 py-3 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody>
              {visibleUsers.map((item) => {
                const savedBudget = item.daily_budget_override == null ? "" : String(item.daily_budget_override);
                const draftBudget = budgetDrafts[item.id] ?? "";
                const budgetDirty = draftBudget.trim() !== savedBudget;
                const displayName = item.display_name || item.email;
                const initial = displayName.slice(0, 1).toUpperCase();
                return (
                  <tr key={item.id} className="transition-colors hover:bg-slate-50/80">
                    <th scope="row" className="max-w-[300px] border-b border-slate-100 px-4 py-3.5 font-normal">
                      <div className="flex min-w-0 items-center gap-3">
                        <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-slate-100 text-xs font-semibold text-slate-700">
                          {initial}
                        </span>
                        <div className="min-w-0 flex-1">
                          <p className="flex items-center gap-1.5 font-medium text-slate-950">
                            <span className="truncate" title={displayName}>{displayName}</span>
                            {item.is_demo ? <span className="shrink-0 rounded bg-amber-50 px-1.5 py-0.5 text-[11px] font-medium text-amber-700">Demo</span> : null}
                            {item.id === session.user?.id ? <span className="shrink-0 rounded bg-brand-50 px-1.5 py-0.5 text-[11px] font-medium text-brand-700">当前</span> : null}
                          </p>
                          <p className="mt-0.5 truncate text-xs text-slate-500" title={item.email}>{item.email}</p>
                        </div>
                      </div>
                    </th>
                    <td className="border-b border-slate-100 px-3 py-3.5">
                      <Select aria-label={`${item.email} 的角色`} containerClassName="w-28" value={item.role} disabled={busyId === item.id || item.id === session.user?.id} onChange={(event) => void saveRole(item, event.target.value as User["role"])}>
                        <option value="user">用户</option>
                        <option value="admin">管理员</option>
                      </Select>
                    </td>
                    <td className="border-b border-slate-100 px-3 py-3.5">
                      <StatusBadge variant={item.is_active ? "success" : "error"}>{item.is_active ? "启用" : "停用"}</StatusBadge>
                    </td>
                    <td className="border-b border-slate-100 px-3 py-3.5">
                      <div className="flex items-center gap-2">
                        <input
                          aria-label={`${item.email} 的日预算覆盖`}
                          value={draftBudget}
                          onChange={(event) => setBudgetDrafts((current) => ({ ...current, [item.id]: event.target.value }))}
                          placeholder="继承默认"
                          type="number"
                          min="0"
                          step="0.01"
                          className="h-9 w-28 rounded-lg border border-slate-300 bg-white px-2.5 text-xs tabular-nums text-slate-800 placeholder:text-slate-400 focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/15 focus-visible:outline-none"
                        />
                        <Button type="button" size="sm" variant={budgetDirty ? "primary" : "ghost"} disabled={busyId === item.id} onClick={() => void saveBudget(item)}>保存</Button>
                      </div>
                    </td>
                    <td className="border-b border-slate-100 px-4 py-3.5">
                      <div className="flex justify-end gap-2">
                        <Button type="button" size="sm" variant="secondary" disabled={busyId === item.id} onClick={() => changeResetDialog(item)}>重置密码</Button>
                        <Button type="button" size="sm" variant="ghost" disabled={busyId === item.id || item.id === session.user?.id} onClick={() => changeStatusDialog(item)}>{item.is_active ? "停用" : "启用"}</Button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </section>
      )}
      <ModalDialog
        open={createOpen}
        ariaLabel="创建用户对话框"
        title="创建用户"
        busy={createBusy}
        maxWidthClass="w-[min(92vw,32rem)]"
        onClose={() => changeCreateDialog(false)}
      >
        <form onSubmit={create} className="space-y-4">
          <Input label="邮箱" type="email" value={createEmail} onChange={(event) => setCreateEmail(event.target.value)} autoFocus required />
          <Input label="显示名称" value={createName} onChange={(event) => setCreateName(event.target.value)} />
          <Input label="初始密码" type="password" value={createPassword} onChange={(event) => setCreatePassword(event.target.value)} minLength={PASSWORD_MIN_LENGTH} maxLength={PASSWORD_MAX_LENGTH} helperText="12-128 个字符。" required />
          <Select label="角色" value={createRole} onChange={(event) => setCreateRole(event.target.value as User["role"])}>
            <option value="user">用户</option>
            <option value="admin">管理员</option>
          </Select>
          {createOpen && dialogError ? <Alert variant="error" className="[overflow-wrap:anywhere]">{dialogError}</Alert> : null}
          <div className="flex justify-end gap-2 pt-2">
            <Button type="button" variant="secondary" disabled={createBusy} onClick={() => changeCreateDialog(false)}>取消</Button>
            <Button type="submit" loading={createBusy} disabled={!createEmail.trim() || !validPassword(createPassword)}>创建</Button>
          </div>
        </form>
      </ModalDialog>
      <ModalDialog
        open={Boolean(resetTarget)}
        ariaLabel="重置密码对话框"
        title="重置密码"
        busy={Boolean(resetTarget && busyId === resetTarget.id)}
        maxWidthClass="w-[min(92vw,28rem)]"
        onClose={() => changeResetDialog(null)}
      >
        <form onSubmit={confirmReset} className="space-y-4">
          <p className="text-sm text-slate-600 [overflow-wrap:anywhere]">{resetTarget?.email}</p>
          <Input label="新密码" type="password" value={resetPassword} onChange={(event) => setResetPassword(event.target.value)} minLength={PASSWORD_MIN_LENGTH} maxLength={PASSWORD_MAX_LENGTH} helperText="12-128 个字符；重置后旧登录凭据立即失效。" autoFocus required />
          {resetTarget && dialogError ? <Alert variant="error" className="[overflow-wrap:anywhere]">{dialogError}</Alert> : null}
          <div className="flex justify-end gap-2 pt-2">
            <Button type="button" variant="secondary" onClick={() => changeResetDialog(null)} disabled={Boolean(busyId)}>取消</Button>
            <Button type="submit" loading={Boolean(resetTarget && busyId === resetTarget.id)} disabled={!validPassword(resetPassword)}>重置</Button>
          </div>
        </form>
      </ModalDialog>
      <ConfirmDialog open={Boolean(pendingDeactivate)} title={pendingDeactivate?.is_active ? "停用用户" : "启用用户"} description={pendingDeactivate?.is_active ? `${pendingDeactivate.email} 将无法继续登录，已有数据不会删除。` : `${pendingDeactivate?.email ?? ""} 将恢复登录权限。`} confirmLabel={pendingDeactivate?.is_active ? "确认停用" : "确认启用"} busy={Boolean(pendingDeactivate && busyId === pendingDeactivate.id)} error={pendingDeactivate ? dialogError : ""} onClose={() => changeStatusDialog(null)} onConfirm={() => void confirmDeactivate()} />
    </main>
  );
}
