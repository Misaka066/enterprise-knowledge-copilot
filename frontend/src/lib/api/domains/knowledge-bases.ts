import type { KnowledgeBase, KnowledgeBasePublishPolicy, Permission, RedactionAllowlist } from "../types";
import { apiDelete, apiGet, apiPatch, apiPost } from "../transport";

export type KnowledgeBaseListOptions = {
  q?: string;
  workspaceId?: string;
  status?: string;
  limit?: number;
  offset?: number;
};

export async function listKnowledgeBases(
  token: string,
  options: KnowledgeBaseListOptions = {},
  signal?: AbortSignal,
): Promise<KnowledgeBase[]> {
  const params = new URLSearchParams();
  if (options.q?.trim()) params.set("q", options.q.trim());
  if (options.workspaceId) params.set("workspace_id", options.workspaceId);
  if (options.status) params.set("status", options.status);
  if (options.limit != null) params.set("limit", String(options.limit));
  if (options.offset != null) params.set("offset", String(options.offset));
  const query = params.toString();
  return apiGet<KnowledgeBase[]>(`/knowledge-bases${query ? `?${query}` : ""}`, token, signal);
}

export async function getKnowledgeBase(token: string, kbId: string): Promise<KnowledgeBase> {
  return apiGet<KnowledgeBase>(`/knowledge-bases/${kbId}`, token);
}

export async function createKnowledgeBase(
  token: string,
  payload: { name: string; description: string; embedding_model?: string; workspace_id?: string },
): Promise<KnowledgeBase> {
  return apiPost<KnowledgeBase>("/knowledge-bases", payload, token);
}

export async function updateKnowledgeBase(
  token: string,
  kbId: string,
  payload: {
    name?: string;
    description?: string;
    status?: string;
    publish_policy?: KnowledgeBasePublishPolicy;
    redaction_allowlist?: RedactionAllowlist;
  },
): Promise<KnowledgeBase> {
  return apiPatch<KnowledgeBase>(`/knowledge-bases/${kbId}`, payload, token);
}

export type ReparseAllResult = { queued: number; skipped: number; job_ids: string[] };

/** Re-parse every served document, e.g. after the redaction allowlist changed. Owner only. */
export async function reparseAllDocuments(token: string, kbId: string): Promise<ReparseAllResult> {
  return apiPost<ReparseAllResult>(`/knowledge-bases/${kbId}/reparse-all`, {}, token);
}

export async function deleteKnowledgeBase(token: string, kbId: string): Promise<void> {
  return apiDelete(`/knowledge-bases/${kbId}`, token);
}

export type KnowledgeBaseDeletionImpact = {
  knowledge_base_id: string;
  documents: number;
  conversations: number;
  agent_runs: number;
  active_agent_runs: number;
  service_tickets: number;
  unreconciled_external_writes: number;
};

export async function getKnowledgeBaseDeletionImpact(
  token: string,
  kbId: string,
): Promise<KnowledgeBaseDeletionImpact> {
  return apiGet<KnowledgeBaseDeletionImpact>(`/knowledge-bases/${kbId}/deletion-impact`, token);
}

export async function listPermissions(token: string, kbId: string): Promise<Permission[]> {
  return apiGet<Permission[]>(`/knowledge-bases/${kbId}/permissions`, token);
}

export async function grantPermission(
  token: string,
  kbId: string,
  payload: { user_id: string; level: "read" | "write" | "owner"; can_consume_ai?: boolean },
): Promise<{ status: string; user_id: string; level: string; can_consume_ai: boolean }> {
  return apiPost(`/knowledge-bases/${kbId}/permissions`, payload, token);
}

export async function revokePermission(
  token: string,
  kbId: string,
  userId: string,
): Promise<void> {
  return apiDelete(`/knowledge-bases/${kbId}/permissions/${userId}`, token);
}
