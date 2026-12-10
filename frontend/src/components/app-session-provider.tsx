"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { usePathname, useRouter } from "next/navigation";
import {
  AUTH_EXPIRED_EVENT,
  clearStoredToken,
  getStoredToken,
  probeCookieSession,
  COOKIE_SESSION_TOKEN,
} from "@/lib/api/transport";
import {
  getCurrentUser,
  getCurrentUserBudget,
  logout as logoutSession,
} from "@/lib/api/domains/auth";
import { getUserPreferences } from "@/lib/api/domains/preferences";
import { listWorkspaces } from "@/lib/api/domains/workspaces";
import type { User, UserBudget, UserPreferences, Workspace } from "@/lib/api/types";
import { clearSettingsDraftsForUser } from "@/features/settings/settings-draft-storage";

export type AppSessionStatus =
  | "loading"
  | "anonymous"
  | "authenticated"
  | "unavailable"
  | "expired";

type AppSessionContextValue = {
  status: AppSessionStatus;
  token: string;
  user: User | null;
  budget: UserBudget | null;
  preferences: UserPreferences | null;
  workspaces: Workspace[];
  currentWorkspaceId: string;
  currentWorkspace: Workspace | null;
  setCurrentWorkspaceId: (workspaceId: string) => void;
  error: string;
  refreshSession: () => Promise<void>;
  refreshWorkspaces: (selectWorkspaceId?: string) => Promise<void>;
  refreshPreferences: () => Promise<void>;
  logout: () => Promise<void>;
};

const AppSessionContext = createContext<AppSessionContextValue | null>(null);
const WORKSPACE_STORAGE_PREFIX = "ekc.current-workspace";

function loginHref(location: string) {
  if (!location || location.startsWith("/login")) return "/login";
  return `/login?next=${encodeURIComponent(location)}`;
}

export function AppSessionProvider({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const queryClient = useQueryClient();
  const [token, setToken] = useState("");
  const [tokenInitialized, setTokenInitialized] = useState(false);
  const [statusOverride, setStatusOverride] = useState<AppSessionStatus | null>(null);
  const [sessionError, setSessionError] = useState("");
  const [currentWorkspaceId, setCurrentWorkspaceIdState] = useState("");

  useEffect(() => {
    let cancelled = false;
    const bootstrap = async () => {
      const existing = getStoredToken();
      if (existing) {
        if (!cancelled) {
          setToken(existing);
          setTokenInitialized(true);
        }
        return;
      }
      const restored = await probeCookieSession();
      if (cancelled) return;
      if (restored === "authenticated") {
        queryClient.clear();
        setToken(COOKIE_SESSION_TOKEN);
        setStatusOverride(null);
      } else if (restored === "unavailable") {
        setToken("");
        setStatusOverride("unavailable");
        setSessionError("暂时无法连接服务，请检查后端状态后重试。");
      } else {
        setToken("");
        setStatusOverride(null);
      }
      setTokenInitialized(true);
    };
    void bootstrap();
    return () => {
      cancelled = true;
    };
  }, [queryClient]);

  useEffect(() => {
    if (!tokenInitialized) return;
    const nextToken = getStoredToken();
    if (nextToken === token) return;
    // Domain query keys intentionally omit the bearer token. Clear them at
    // the identity boundary so one user can never observe another user's
    // cached settings, workspaces or provider metadata.
    queryClient.clear();
    setToken(nextToken);
  }, [queryClient, token, tokenInitialized]);

  const userQuery = useQuery({
    queryKey: ["session", "me"],
    queryFn: () => getCurrentUser(token),
    enabled: Boolean(token),
    retry: false,
  });
  const workspacesQuery = useQuery({
    queryKey: ["session", "workspaces"],
    queryFn: () => listWorkspaces(token),
    enabled: Boolean(token),
    retry: false,
  });
  const budgetQuery = useQuery({
    queryKey: ["session", "budget"],
    queryFn: () => getCurrentUserBudget(token),
    enabled: Boolean(token),
    retry: false,
    refetchInterval: 60_000,
  });
  const preferencesQuery = useQuery({
    queryKey: ["session", "preferences"],
    queryFn: () => getUserPreferences(token),
    enabled: Boolean(token),
    retry: false,
  });

  const userId = userQuery.data?.id ?? "";
  const workspaces = useMemo(() => workspacesQuery.data ?? [], [workspacesQuery.data]);
  useEffect(() => {
    if (!userId || workspaces.length === 0) {
      setCurrentWorkspaceIdState("");
      return;
    }
    if (workspaces.some((workspace) => workspace.id === currentWorkspaceId)) return;
    const stored = window.localStorage.getItem(`${WORKSPACE_STORAGE_PREFIX}:${userId}`) ?? "";
    const next = workspaces.some((workspace) => workspace.id === stored)
      ? stored
      : workspaces[0].id;
    setCurrentWorkspaceIdState(next);
    window.localStorage.setItem(`${WORKSPACE_STORAGE_PREFIX}:${userId}`, next);
  }, [currentWorkspaceId, userId, workspaces]);

  const setCurrentWorkspaceId = useCallback((workspaceId: string) => {
    if (!userId || !workspaces.some((workspace) => workspace.id === workspaceId)) return;
    setCurrentWorkspaceIdState(workspaceId);
    window.localStorage.setItem(`${WORKSPACE_STORAGE_PREFIX}:${userId}`, workspaceId);
  }, [userId, workspaces]);

  const refreshSession = useCallback(async () => {
    await queryClient.cancelQueries();
    queryClient.clear();
    setStatusOverride("loading");
    setSessionError("");
    let nextToken = getStoredToken();
    if (!nextToken) {
      const restored = await probeCookieSession();
      if (restored === "unavailable") {
        setToken("");
        setStatusOverride("unavailable");
        setSessionError("暂时无法连接服务，请检查后端状态后重试。");
        return;
      }
      if (restored === "anonymous") {
        setToken("");
        setStatusOverride("anonymous");
        return;
      }
      nextToken = COOKIE_SESSION_TOKEN;
    }
    setToken(nextToken);
    setStatusOverride(null);
    await Promise.allSettled([
      queryClient.fetchQuery({
        queryKey: ["session", "me"],
        queryFn: () => getCurrentUser(nextToken),
        retry: false,
      }),
      queryClient.fetchQuery({
        queryKey: ["session", "budget"],
        queryFn: () => getCurrentUserBudget(nextToken),
        retry: false,
      }),
      queryClient.fetchQuery({
        queryKey: ["session", "preferences"],
        queryFn: () => getUserPreferences(nextToken),
        retry: false,
      }),
      queryClient.fetchQuery({
        queryKey: ["session", "workspaces"],
        queryFn: () => listWorkspaces(nextToken),
        retry: false,
      }),
    ]);
  }, [queryClient]);

  const refreshWorkspaces = useCallback(async (selectWorkspaceId?: string) => {
    // 隐式或显式创建工作区后刷新工作区列表；不清全缓存。
    if (selectWorkspaceId && userId) {
      window.localStorage.setItem(
        `${WORKSPACE_STORAGE_PREFIX}:${userId}`,
        selectWorkspaceId,
      );
    }
    await queryClient.invalidateQueries({ queryKey: ["session", "workspaces"] });
    // 刷新后再选中：若 id 无效，同步 effect 会自动回退到已存储或首个工作区。
    if (selectWorkspaceId) setCurrentWorkspaceIdState(selectWorkspaceId);
  }, [queryClient, userId]);

  const refreshPreferences = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: ["session", "preferences"] });
  }, [queryClient]);

  useEffect(() => {
    function handleExpired() {
      clearStoredToken();
      setToken("");
      setStatusOverride("expired");
      setSessionError("");
      void queryClient.cancelQueries({ queryKey: ["session"] });
      queryClient.clear();
      if (pathname !== "/login") {
        router.replace(loginHref(`${window.location.pathname}${window.location.search}`));
      }
    }

    window.addEventListener(AUTH_EXPIRED_EVENT, handleExpired);
    return () => window.removeEventListener(AUTH_EXPIRED_EVENT, handleExpired);
  }, [pathname, queryClient, router]);

  // finding-13: 主动探测 demo 会话过期，而不是被动等下一个请求 401。过期时
  // dispatch AUTH_EXPIRED 统一走登录重定向，避免用户正打字时被后台轮询踢出。
  // REV-103: setTimeout 在 userQuery 失败拿不到 demo_session_expires_at 时静默
  // 失效，回退到"被动等 401"。加低频 interval 兜底校验：即使 setTimeout 被节流/
  // 数据缺失，每 30s 仍检查一次是否已过期。
  useEffect(() => {
    const demoUser = userQuery.data;
    if (!demoUser?.is_demo) return;
    const checkExpiry = () => {
      if (!demoUser.demo_session_expires_at) return;
      const expiresAt = new Date(demoUser.demo_session_expires_at).getTime();
      if (Number.isNaN(expiresAt)) return;
      if (Date.now() >= expiresAt) {
        window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT));
      }
    };
    // 精确过期定时器（主路径）
    let timer: number | undefined;
    if (demoUser.demo_session_expires_at) {
      const expiresAt = new Date(demoUser.demo_session_expires_at).getTime();
      if (!Number.isNaN(expiresAt)) {
        timer = window.setTimeout(() => {
          window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT));
        }, Math.max(0, expiresAt - Date.now()));
      }
    }
    // 兜底：低频 interval 对抗 setTimeout 被节流/数据缺失
    const interval = window.setInterval(checkExpiry, 30_000);
    return () => {
      if (timer !== undefined) window.clearTimeout(timer);
      window.clearInterval(interval);
    };
  }, [userQuery.data]);

  const logout = useCallback(async () => {
    setSessionError("");
    try {
      await logoutSession();
    } catch (err) {
      setSessionError(err instanceof Error ? err.message : "退出登录失败，请重试。");
      return;
    }
    clearSettingsDraftsForUser(userQuery.data?.id ?? "");
    clearStoredToken();
    setToken("");
    setStatusOverride("anonymous");
    queryClient.clear();
    router.push("/login");
    router.refresh();
  }, [queryClient, router, userQuery.data?.id]);

  // The initial token read happens after hydration. Keep the route guard in a
  // loading state until then so a valid deep link is never bounced to /login.
  const loading = !tokenInitialized || (Boolean(token) && (userQuery.isLoading || workspacesQuery.isLoading));
  const error = sessionError || userQuery.error || workspacesQuery.error;
  const status: AppSessionStatus = statusOverride
    ?? (loading
      ? "loading"
      : !token
        ? "anonymous"
        : userQuery.data
          ? "authenticated"
          : userQuery.isError
            ? "unavailable"
            : "loading");
  const value = useMemo<AppSessionContextValue>(
    () => ({
      status,
      token,
      user: userQuery.data ?? null,
      budget: budgetQuery.data ?? null,
      preferences: preferencesQuery.data ?? null,
      workspaces,
      currentWorkspaceId,
      currentWorkspace: workspaces.find((workspace) => workspace.id === currentWorkspaceId) ?? null,
      setCurrentWorkspaceId,
      error: typeof error === "string" ? error : error instanceof Error ? error.message : "",
      refreshSession,
      refreshWorkspaces,
      refreshPreferences,
      logout,
    }),
    [
      currentWorkspaceId,
      budgetQuery.data,
      error,
      logout,
      refreshSession,
      refreshWorkspaces,
      refreshPreferences,
      setCurrentWorkspaceId,
      status,
      token,
      userQuery.data,
      preferencesQuery.data,
      workspaces,
    ],
  );

  return <AppSessionContext.Provider value={value}>{children}</AppSessionContext.Provider>;
}

export function useAppSession() {
  const context = useContext(AppSessionContext);
  if (!context) throw new Error("useAppSession 必须在 AppSessionProvider 内使用");
  return context;
}
