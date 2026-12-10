import type { Memory } from "../types";
import { apiDelete, apiGet, apiPost } from "../transport";

export const listMemories = (
  token: string, workspaceId?: string, state: "active" | "pending_conflict" | "visible" = "active",
) => {
  const params = new URLSearchParams();
  if (workspaceId) params.set("workspace_id", workspaceId);
  if (state !== "active") params.set("state", state);
  const query = params.toString();
  return apiGet<Memory[]>(`/memories${query ? `?${query}` : ""}`, token);
};

export const confirmMemory = (token: string, memoryId: string) =>
  apiPost<Memory>(`/memories/${memoryId}/confirm`, {}, token);

export const rejectMemory = (token: string, memoryId: string) =>
  apiPost<Memory>(`/memories/${memoryId}/reject`, {}, token);

export const deleteMemory = (token: string, memoryId: string) =>
  apiDelete(`/memories/${memoryId}`, token);

export const clearPrivateMemories = (token: string) =>
  apiDelete("/memories?scope=global_private", token);
