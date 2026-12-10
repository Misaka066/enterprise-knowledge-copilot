import type { User, UserBudget } from "../types";
import { apiGet, apiPatch, apiPost, apiPut, markCookieSessionActive, requestForm } from "../transport";

export async function login(email: string, password: string): Promise<void> {
  const body = new URLSearchParams({ username: email, password });
  await requestForm<unknown>("/auth/login", body, {
    errorMessage: "登录失败",
  });
  markCookieSessionActive();
}

export const logout = () => requestForm<{ ok: boolean }>("/auth/logout", new URLSearchParams());

export const getCurrentUser = (token: string) => apiGet<User>("/auth/me", token);

export const getCurrentUserBudget = (token: string) =>
  apiGet<UserBudget>("/auth/me/budget", token);

export async function listUsers(token: string): Promise<User[]> {
  return apiGet<User[]>("/users", token);
}

export async function createUser(
  token: string,
  payload: { email: string; password: string; display_name?: string; role?: "admin" | "user" },
): Promise<User> {
  return apiPost<User>("/users", payload, token);
}

export async function updateUser(
  token: string,
  userId: string,
  payload: Partial<Pick<User, "display_name" | "role" | "is_active">>,
): Promise<User> {
  return apiPatch<User>(`/users/${userId}`, payload, token);
}

export async function resetUserPassword(
  token: string,
  userId: string,
  password: string,
): Promise<User> {
  return apiPost<User>(`/users/${userId}/reset-password`, { password }, token);
}

export async function deactivateUser(token: string, userId: string): Promise<User> {
  return apiPatch<User>(`/users/${userId}/deactivate`, {}, token);
}

export async function updateUserBudget(
  token: string,
  userId: string,
  dailyBudgetOverride: number | null,
): Promise<User> {
  return apiPut<User>(`/users/${userId}/budget`, { daily_budget_override: dailyBudgetOverride }, token);
}
