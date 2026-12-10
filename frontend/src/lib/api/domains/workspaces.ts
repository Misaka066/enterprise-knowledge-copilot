import type { Workspace, WorkspaceAiPolicy, WorkspaceMember } from "../types";
import { apiDelete, apiGet, apiPatch, apiPost, apiPut } from "../transport";

export type WorkspaceCostRow = {
  purpose: string;
  model: string;
  user_id: string | null;
  agent_run_id: string | null;
  currency: string;
  billing_mode: string;
  cost_basis: string;
  cost: number;
  reserved: number;
  calls: number;
};

export const listWorkspaces = (token: string) => apiGet<Workspace[]>("/workspaces", token);

export const createWorkspace = (token: string, name: string) =>
  apiPost<Workspace>("/workspaces", { name }, token);

export const updateWorkspace = (token: string, workspaceId: string, name: string) =>
  apiPatch<Workspace>(`/workspaces/${workspaceId}`, { name }, token);

export const listWorkspaceMembers = (token: string, workspaceId: string) =>
  apiGet<WorkspaceMember[]>(`/workspaces/${workspaceId}/members`, token);

export const upsertWorkspaceMember = (
  token: string,
  workspaceId: string,
  payload: { user_id?: string; email?: string; role: WorkspaceMember["role"] },
) => apiPut<WorkspaceMember>(`/workspaces/${workspaceId}/members`, payload, token);

export const removeWorkspaceMember = (
  token: string,
  workspaceId: string,
  userId: string,
) => apiDelete(`/workspaces/${workspaceId}/members/${userId}`, token);

export const transferWorkspaceOwnership = (
  token: string,
  workspaceId: string,
  userId: string,
) => apiPost<Workspace>(`/workspaces/${workspaceId}/transfer-ownership`, { user_id: userId }, token);

export const getWorkspacePolicy = (token: string, id: string) =>
  apiGet<WorkspaceAiPolicy>(`/workspaces/${id}/ai-policy`, token);

export const updateWorkspacePolicy = (
  token: string,
  id: string,
  policy: Partial<WorkspaceAiPolicy>,
) => apiPut<WorkspaceAiPolicy>(`/workspaces/${id}/ai-policy`, policy, token);

export const getWorkspaceCosts = (token: string, id: string) =>
  apiGet<{ workspace_id: string; items: WorkspaceCostRow[] }>(
    `/workspaces/${id}/costs`,
    token,
  );
