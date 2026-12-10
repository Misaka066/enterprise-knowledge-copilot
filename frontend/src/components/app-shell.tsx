"use client";

import { useEffect, useState } from "react";
import { usePathname, useRouter } from "next/navigation";
import AppHeader from "@/components/app-header";
import { AppSessionProvider, useAppSession } from "@/components/app-session-provider";
import QueryProvider from "@/components/query-provider";
import { UnsavedChangesProvider } from "@/components/unsaved-changes-provider";
import { OverlayProvider } from "@/components/ui/dropdown-menu";

export default function AppShell({ children }: { children: React.ReactNode }) {
  return (
    <QueryProvider>
      <UnsavedChangesProvider>
        <AppSessionProvider>
          <OverlayProvider><AppShellContent>{children}</AppShellContent></OverlayProvider>
        </AppSessionProvider>
      </UnsavedChangesProvider>
    </QueryProvider>
  );
}

function AppShellContent({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const { status, error, refreshSession } = useAppSession();
  const isLogin = pathname === "/login";
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);

  useEffect(() => {
    if (isLogin) return;
    setSidebarCollapsed(window.localStorage.getItem("ekc.sidebar-collapsed") === "true");
  }, [isLogin]);

  useEffect(() => {
    if (!isLogin && status === "anonymous") {
      router.replace(`/login?next=${encodeURIComponent(`${window.location.pathname}${window.location.search}`)}`);
    }
  }, [isLogin, router, status]);

  function updateSidebarCollapsed(next: boolean) {
    setSidebarCollapsed(next);
    window.localStorage.setItem("ekc.sidebar-collapsed", String(next));
  }

  if (!isLogin && status !== "authenticated") {
    const unavailable = status === "unavailable";
    return (
      <div className="min-h-dvh bg-white">
        <AppHeader minimal collapsed={false} onCollapsedChange={() => undefined} />
        <main className="flex min-h-[calc(100dvh-3.5rem)] items-center justify-center px-4 py-10">
          <section className="w-full max-w-md border-l-2 border-slate-300 px-5 py-4">
            <h1 className="text-base font-semibold text-slate-950">
              {unavailable ? "服务暂时不可用" : status === "loading" ? "正在验证登录状态" : "正在前往登录页"}
            </h1>
            <p className="mt-2 text-sm leading-6 text-slate-600" role="status">
              {unavailable
                ? error || "暂时无法连接服务，请稍后重试。"
                : status === "loading"
                  ? "正在连接服务并恢复你的工作区。"
                  : "登录状态已失效，即将跳转。"}
            </p>
            {unavailable ? (
              <button
                type="button"
                onClick={() => void refreshSession()}
                className="mt-4 min-h-10 rounded-lg bg-brand-600 px-4 text-sm font-medium text-white transition-colors hover:bg-brand-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500 focus-visible:ring-offset-2"
              >
                重试连接
              </button>
            ) : null}
          </section>
        </main>
      </div>
    );
  }

  return (
    <div
      className={
        isLogin
          ? "min-h-dvh"
          : `min-h-dvh ${sidebarCollapsed ? "lg:pl-14" : "lg:pl-[280px]"}`
      }
    >
      {!isLogin ? (
        <AppHeader collapsed={sidebarCollapsed} onCollapsedChange={updateSidebarCollapsed} />
      ) : null}
      {children}
    </div>
  );
}
