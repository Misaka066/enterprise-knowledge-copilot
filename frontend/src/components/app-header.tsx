"use client";

import Link from "next/link";
import { type ComponentProps, type MouseEvent, useEffect, useState } from "react";
import { usePathname, useRouter } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import { useAppSession } from "@/components/app-session-provider";
import { useUnsavedChanges } from "@/components/unsaved-changes-provider";
import { listWorkspaceConversations } from "@/lib/api/domains/chat";
import { CreateWorkspaceDialog } from "@/components/create-workspace-dialog";
import { BrandMark } from "@/components/ui/brand-mark";
import { Drawer } from "@/components/ui/drawer";
import { DropdownMenu, dropdownItemClassName } from "@/components/ui/dropdown-menu";
import { Icon, IconButton, type IconName } from "@/components/ui/icon";

type NavItem = { href: string; label: string; icon: IconName };

const primaryNav: NavItem[] = [
  { href: "/", label: "工作台", icon: "new-message" },
  { href: "/kb", label: "知识库", icon: "library" },
];
const accountNav: NavItem[] = [
  { href: "/memories", label: "个人记忆", icon: "memory" },
  { href: "/workspaces", label: "工作区", icon: "workspace" },
  { href: "/settings", label: "个人设置", icon: "settings" },
];
const adminNav: NavItem[] = [
  { href: "/admin/observability", label: "运维观测", icon: "activity" },
  { href: "/admin/settings", label: "系统设置", icon: "sliders" },
  { href: "/admin/users", label: "用户管理", icon: "users" },
  { href: "/admin/audit", label: "审计日志", icon: "history" },
];

function pageTitle(pathname: string) {
  if (pathname === "/") return "工作台";
  if (pathname.startsWith("/kb")) return "知识库";
  if (pathname.startsWith("/memories")) return "个人记忆";
  if (pathname.startsWith("/workspaces")) return "工作区";
  if (pathname.startsWith("/admin/observability")) return "运维观测";
  if (pathname.startsWith("/admin/users")) return "用户管理";
  if (pathname.startsWith("/admin/audit")) return "审计日志";
  if (pathname.startsWith("/admin/settings")) return "系统设置";
  if (pathname.startsWith("/settings")) return "个人设置";
  if (pathname.startsWith("/eval")) return "评测中台";
  if (pathname.startsWith("/data")) return "数据中台";
  if (pathname.startsWith("/debug")) return "检索调试";
  return "Enterprise Knowledge";
}

function safeRemaining(expiresAt: string | null | undefined) {
  if (!expiresAt) return "";
  const milliseconds = new Date(expiresAt).getTime() - Date.now();
  if (!Number.isFinite(milliseconds) || milliseconds <= 0) return "会话即将结束";
  const minutes = Math.ceil(milliseconds / 60_000);
  const hours = Math.floor(minutes / 60);
  return hours > 0 ? `演示会话剩余 ${hours} 小时 ${minutes % 60} 分钟` : `演示会话剩余 ${minutes} 分钟`;
}

function GuardedLink({ onClick, ...props }: ComponentProps<typeof Link>) {
  const { confirmNavigation } = useUnsavedChanges();
  function handleClick(event: MouseEvent<HTMLAnchorElement>) {
    onClick?.(event);
    if (
      event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey
    ) return;
    if (!confirmNavigation()) event.preventDefault();
  }
  return <Link {...props} onClick={handleClick} />;
}

function Brand({ collapsed = false }: { collapsed?: boolean }) {
  return (
    <GuardedLink href="/" className="flex min-w-0 items-center gap-2.5 rounded-lg text-slate-950">
      <BrandMark size="md" />
      <span className={collapsed ? "sr-only" : "min-w-0"}>
        <span className="block truncate text-sm font-semibold">Enterprise Knowledge</span>
        <span className="block text-xs text-slate-500">知识运营工作台</span>
      </span>
    </GuardedLink>
  );
}

function WorkspaceSwitcher({ compact = false, onChoose }: { compact?: boolean; onChoose?: () => void }) {
  const { workspaces, currentWorkspaceId, setCurrentWorkspaceId } = useAppSession();
  if (!workspaces.length) return null;
  return (
    <label className={`block min-w-0 ${compact ? "" : "px-1"}`}>
      <span className={compact ? "sr-only" : "mb-1.5 block text-xs text-slate-500"}>当前工作区</span>
      <div className="relative min-w-0">
        <select
          aria-label="当前工作区"
          value={currentWorkspaceId}
          onChange={(event) => {
            setCurrentWorkspaceId(event.target.value);
            onChoose?.();
          }}
          className="app-select min-h-9 w-full min-w-0 appearance-none truncate rounded-lg border border-slate-300 bg-white pl-2.5 pr-8 text-sm font-medium text-slate-800 outline-none transition-colors hover:border-slate-400 focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/15 focus-visible:outline-none"
        >
          {workspaces.map((workspace) => <option key={workspace.id} value={workspace.id}>{workspace.name}</option>)}
        </select>
        <Icon
          name="chevron-down"
          size="sm"
          className="pointer-events-none absolute right-2.5 top-1/2 -translate-y-1/2 text-slate-400"
        />
      </div>
    </label>
  );
}

function NavLink({ item, collapsed = false, onNavigate }: { item: NavItem; collapsed?: boolean; onNavigate?: () => void }) {
  const pathname = usePathname();
  const active = item.href === "/" ? pathname === "/" : pathname === item.href || pathname.startsWith(`${item.href}/`);
  return (
    <GuardedLink
      href={item.href}
      title={collapsed ? item.label : undefined}
      onClick={onNavigate}
      aria-current={active ? "page" : undefined}
      className={`flex min-h-9 min-w-0 items-center gap-2.5 rounded-lg px-2.5 text-sm font-medium transition-[background-color,color] duration-150 ${
        active ? "bg-brand-50 text-brand-700" : "text-slate-600 hover:bg-slate-100 hover:text-slate-950"
      } ${collapsed ? "justify-center px-0" : ""}`}
    >
      <Icon name={item.icon} className="h-4 w-4 shrink-0" />
      <span className={collapsed ? "sr-only" : "min-w-0 flex-1 truncate"}>{item.label}</span>
    </GuardedLink>
  );
}

function ConversationHistory({
  collapsed = false,
  onExpand,
  onNavigate,
}: {
  collapsed?: boolean;
  onExpand?: () => void;
  onNavigate?: () => void;
}) {
  const router = useRouter();
  const { token, currentWorkspaceId, status } = useAppSession();
  const [expanded, setExpanded] = useState(false);
  const [query, setQuery] = useState("");
  const [settledQuery, setSettledQuery] = useState("");
  const [offset, setOffset] = useState(0);
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setSettledQuery(query.trim());
      setOffset(0);
    }, 220);
    return () => window.clearTimeout(timer);
  }, [query]);
  useEffect(() => setOffset(0), [currentWorkspaceId]);

  const conversationsQuery = useQuery({
    queryKey: ["sidebar-conversations", currentWorkspaceId, settledQuery, offset],
    queryFn: () => listWorkspaceConversations(token, currentWorkspaceId, { q: settledQuery, limit: 18, offset }),
    enabled: status === "authenticated" && Boolean(token) && Boolean(currentWorkspaceId) && !collapsed,
    retry: false,
  });
  const conversations = conversationsQuery.data ?? [];
  const visibleConversations = expanded || settledQuery ? conversations : conversations.slice(0, 3);
  if (collapsed) {
    return (
      <div className="flex justify-center border-t border-slate-200 py-2">
        <IconButton label="展开侧栏查看会话记录" icon="history" onClick={() => onExpand?.()} />
      </div>
    );
  }
  return (
    <section aria-label="会话历史" className="mt-2.5 border-t border-slate-200 pt-2.5">
      <div className="flex items-center justify-between px-3 pb-1.5">
        <h2 className="text-xs font-medium text-slate-500">
          会话记录{conversations.length ? <span className="ml-1 tabular-nums text-xs text-slate-500">({conversations.length})</span> : null}
        </h2>
        <button
          type="button"
          onClick={() => setExpanded((current) => !current)}
          className="rounded px-1.5 py-0.5 text-xs font-medium text-slate-600 transition-colors hover:bg-slate-100 hover:text-slate-950"
        >
          {expanded ? "收起" : "展开搜索"}
        </button>
      </div>
      {expanded ? (
        <label className="relative mx-3 mb-2 block">
          <Icon name="search" className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />
          <input
            aria-label="搜索会话"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="搜索会话"
            className="h-8 w-full min-w-0 rounded-lg border border-slate-200 bg-slate-50 px-8 text-xs text-slate-800 placeholder:text-slate-500 focus:border-brand-500 focus:bg-white focus:outline-none focus:ring-2 focus:ring-brand-500/15 focus-visible:outline-none"
          />
        </label>
      ) : null}
      <div className={`app-scroller overflow-y-auto px-2 py-1 ${expanded ? "max-h-48" : ""}`}>
        {conversationsQuery.isLoading ? (
          <div className="space-y-1 px-1 py-1"><div className="skeleton h-6 w-full rounded-lg" /><div className="skeleton h-6 w-4/5 rounded-lg" /></div>
        ) : conversationsQuery.isError ? (
          <p className="px-2 py-2 text-xs leading-5 text-slate-500">历史记录暂时不可用。</p>
        ) : visibleConversations.length === 0 ? (
          <p className="px-2 py-2 text-xs leading-5 text-slate-500">还没有会话。</p>
        ) : visibleConversations.map((conversation) => (
          <button
            key={conversation.id}
            type="button"
            title={conversation.title}
            onClick={() => {
              router.push(`/?conversation=${encodeURIComponent(conversation.id)}`);
              onNavigate?.();
            }}
            className="block w-full min-w-0 rounded-lg px-2 py-1 text-left text-[13px] text-slate-700 transition-colors hover:bg-slate-100 hover:text-slate-950 focus-visible:-outline-offset-2"
          >
            <span className="block truncate">{conversation.title || "未命名会话"}</span>
          </button>
        ))}
        {!expanded && conversations.length > 3 ? (
          <button
            type="button"
            onClick={() => setExpanded(true)}
            className="mt-0.5 w-full rounded-lg px-2 py-1 text-left text-xs font-medium text-brand-700 hover:bg-brand-50"
          >
            查看其余 {conversations.length - 3} 条会话…
          </button>
        ) : null}
        {expanded && conversations.length === 18 ? (
          <button type="button" onClick={() => setOffset((current) => current + 18)} className="mt-1 w-full rounded-lg px-2 py-1.5 text-left text-xs font-medium text-brand-700 hover:bg-brand-50">加载更多</button>
        ) : null}
      </div>
    </section>
  );
}

function AccountMenu({ collapsed = false, onNavigate }: { collapsed?: boolean; onNavigate?: () => void }) {
  const { error, user, logout } = useAppSession();
  const { confirmNavigation } = useUnsavedChanges();
  const remaining = safeRemaining(user?.demo_session_expires_at);
  if (!user) return null;
  return (
    <DropdownMenu
      ariaLabel="账号菜单"
      align="start"
      className="w-60"
      trigger={
        <button
          type="button"
          aria-label="打开账号菜单"
          className={`flex w-full items-center gap-2.5 rounded-lg py-2 pl-2 pr-2.5 text-left transition-colors hover:bg-slate-100 ${collapsed ? "justify-center px-0" : ""}`}
        >
          <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-slate-200 text-xs font-semibold text-slate-700">{(user.display_name || user.email).slice(0, 1).toUpperCase()}</span>
          <span className={collapsed ? "sr-only" : "min-w-0 flex-1"}>
            <span className="block truncate text-sm font-medium text-slate-900">{user.display_name || user.email}</span>
            <span className="block truncate text-xs text-slate-500">{user.is_demo ? "Demo 会话" : user.email}</span>
          </span>
          {!collapsed && <Icon name="chevron-down" className="h-4 w-4 text-slate-400" />}
        </button>
      }
    >
      <div className="border-b border-slate-200 px-3 py-2.5">
        <p className="truncate text-sm font-medium text-slate-900">{user.display_name || user.email}</p>
        <p className="mt-0.5 truncate text-xs text-slate-500">{user.email}</p>
        {remaining ? <p className="mt-2 text-xs text-amber-700">{remaining}</p> : null}
        {error ? <p role="alert" className="mt-2 text-xs text-red-700">{error}</p> : null}
      </div>
      <GuardedLink href="/settings" role="menuitem" onClick={onNavigate} className={`${dropdownItemClassName} flex items-center gap-2`}><Icon name="settings" className="h-4 w-4" />个人设置</GuardedLink>
      <button type="button" role="menuitem" className={`${dropdownItemClassName} mt-1 flex items-center gap-2`} onClick={() => { if (confirmNavigation()) void logout(); }}><Icon name="close" className="h-4 w-4" />退出登录</button>
    </DropdownMenu>
  );
}

function SidebarContent({
  collapsed,
  onCollapsedChange,
  onNavigate,
  showCollapseControl = true,
  hideHeader = false,
}: {
  collapsed: boolean;
  onCollapsedChange: (collapsed: boolean) => void;
  onNavigate?: () => void;
  showCollapseControl?: boolean;
  hideHeader?: boolean;
}) {
  const router = useRouter();
  const { user, token, refreshWorkspaces } = useAppSession();
  const [createWorkspaceOpen, setCreateWorkspaceOpen] = useState(false);
  const canCreateWorkspace = Boolean(user && !user.is_demo);
  return (
    <>
      {!hideHeader ? (
        <div className={`flex h-14 shrink-0 items-center border-b border-slate-200 ${collapsed ? "justify-center px-2" : showCollapseControl ? "justify-between px-3" : "px-3"}`}>
          <Brand collapsed={collapsed} />
          {!collapsed && showCollapseControl ? <IconButton label="收起侧栏" icon="chevron-left" onClick={() => onCollapsedChange(true)} /> : null}
        </div>
      ) : null}
      <div className={`shrink-0 border-b border-slate-100 ${collapsed ? "px-2 py-2.5" : "px-3 py-2.5"}`}>
        {collapsed ? (
          <>
            <IconButton label="展开侧栏以切换工作区" icon="workspace" onClick={() => onCollapsedChange(false)} className="mx-auto" />
            <GuardedLink
              href="/"
              title="新建会话"
              onClick={(event) => {
                event.preventDefault();
                window.dispatchEvent(new Event("ekc:new-conversation"));
                router.push("/");
                onNavigate?.();
              }}
              className="mt-2 flex min-h-9 items-center justify-center rounded-lg border border-slate-300 bg-white px-0 text-sm font-medium text-slate-800 transition-colors hover:border-slate-400 hover:bg-slate-50"
            >
              <Icon name="plus" className="h-4 w-4 shrink-0" /><span className="sr-only">新建会话</span>
            </GuardedLink>
          </>
        ) : (
          <div className="space-y-2">
            <div className="flex items-center gap-1.5">
              <div className="min-w-0 flex-1">
                <WorkspaceSwitcher compact onChoose={onNavigate} />
              </div>
              {canCreateWorkspace ? (
                <IconButton
                  label="新建工作区"
                  icon="plus"
                  iconSize="sm"
                  onClick={() => setCreateWorkspaceOpen(true)}
                  className="h-9 w-9 rounded-lg border border-slate-300 bg-white text-slate-600 hover:border-slate-400 hover:bg-slate-50 hover:text-brand-700"
                />
              ) : null}
            </div>
            <GuardedLink
              href="/"
              onClick={(event) => {
                event.preventDefault();
                window.dispatchEvent(new Event("ekc:new-conversation"));
                router.push("/");
                onNavigate?.();
              }}
              className="flex min-h-9 items-center justify-center gap-1.5 rounded-lg border border-slate-300 bg-white px-2.5 text-sm font-medium text-slate-800 transition-colors hover:border-slate-400 hover:bg-slate-50"
            >
              <Icon name="plus" className="h-4 w-4 shrink-0" /><span>新建会话</span>
            </GuardedLink>
          </div>
        )}
      </div>
      <div className="app-scroller app-scroll-shadows min-h-0 flex-1 overflow-y-auto py-2">
        <nav aria-label="主导航" className={`space-y-0.5 ${collapsed ? "px-2" : "px-3"}`}>
          {primaryNav.concat(user && !user.is_demo ? [{ href: "/data", label: "数据中台", icon: "database" }, { href: "/eval", label: "评测中台", icon: "task" }] : []).map((item) => <NavLink key={item.href} item={item} collapsed={collapsed} onNavigate={onNavigate} />)}
        </nav>
        <ConversationHistory collapsed={collapsed} onExpand={() => onCollapsedChange(false)} onNavigate={onNavigate} />
        <nav aria-label="账户导航" className={`mt-2 space-y-0.5 border-t border-slate-200 pt-2 ${collapsed ? "px-2" : "px-3"}`}>
          {!collapsed ? <p className="px-2.5 pb-0.5 text-xs font-medium text-slate-500">个人与工作区</p> : null}
          {accountNav.map((item) => <NavLink key={item.href} item={item} collapsed={collapsed} onNavigate={onNavigate} />)}
          {user?.role === "admin" && !user.is_demo ? (
            <div className="mt-2 border-t border-slate-100 pt-2">
              {!collapsed ? <p className="px-2.5 pb-0.5 text-xs font-medium text-slate-500">平台管理</p> : null}
              <div className="space-y-0.5">
                {adminNav.map((item) => <NavLink key={item.href} item={item} collapsed={collapsed} onNavigate={onNavigate} />)}
              </div>
            </div>
          ) : null}
          {collapsed ? <IconButton label="展开侧栏" icon="panel-right" onClick={() => onCollapsedChange(false)} className="mx-auto mt-2 flex" /> : null}
        </nav>
      </div>
      <div className={`shrink-0 border-t border-slate-200 bg-white ${collapsed ? "p-2" : "px-3 py-2.5"}`}>
        <AccountMenu collapsed={collapsed} onNavigate={onNavigate} />
      </div>
      <CreateWorkspaceDialog
        open={createWorkspaceOpen}
        token={token}
        onClose={() => setCreateWorkspaceOpen(false)}
        onCreated={async (workspace) => {
          await refreshWorkspaces(workspace.id);
          setCreateWorkspaceOpen(false);
        }}
      />
    </>
  );
}

export default function AppHeader({ minimal = false, collapsed = false, onCollapsedChange }: { minimal?: boolean; collapsed?: boolean; onCollapsedChange?: (collapsed: boolean) => void }) {
  const pathname = usePathname();
  const { status } = useAppSession();
  const [mobileOpen, setMobileOpen] = useState(false);
  const setCollapsed = onCollapsedChange ?? (() => undefined);

  if (minimal) {
    return <header className="border-b border-slate-200 bg-white"><div className="mx-auto flex h-14 max-w-7xl items-center px-4"><Brand /></div></header>;
  }
  if (status !== "authenticated") return null;
  return (
    <>
      <aside className={`fixed inset-y-0 left-0 z-40 hidden flex-col overflow-hidden border-r border-slate-200 bg-white transition-[width] duration-150 lg:flex ${collapsed ? "w-14" : "w-[280px]"}`}>
        <SidebarContent collapsed={collapsed} onCollapsedChange={setCollapsed} />
      </aside>
      <header className="sticky top-0 z-40 flex h-14 items-center justify-between border-b border-slate-200 bg-white px-3 lg:hidden">
        <IconButton label="打开菜单" icon="menu" onClick={() => setMobileOpen(true)} />
        <p className="min-w-0 truncate text-sm font-semibold text-slate-900">{pageTitle(pathname)}</p>
        <div className="w-9" aria-hidden="true" />
      </header>
      <Drawer open={mobileOpen} title="Enterprise Knowledge" side="left" className="max-w-none" onClose={() => setMobileOpen(false)}>
        <div className="flex min-h-full flex-col">
          <SidebarContent collapsed={false} onCollapsedChange={() => undefined} onNavigate={() => setMobileOpen(false)} showCollapseControl={false} hideHeader />
        </div>
      </Drawer>
    </>
  );
}
