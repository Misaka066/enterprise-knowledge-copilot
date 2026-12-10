"use client";

import { useMemo } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  getWorkspaceCosts,
  getWorkspacePolicy,
  updateWorkspacePolicy,
} from "@/lib/api/domains/workspaces";
import type { WorkspaceAiPolicy } from "@/lib/api/types";
import {
  createPolicyUpdate,
  mergePolicyUpdate,
  policyError,
} from "./settings-drafts";
import { settingsDraftKey } from "./settings-draft-storage";
import { usePersistedSettingsDraft } from "./use-persisted-settings-draft";

export function useWorkspacePolicy(token: string, workspaceId: string, userId: string) {
  const queryClient = useQueryClient();
  const policyQuery = useQuery({
    queryKey: ["workspace", workspaceId, "ai-policy"],
    queryFn: () => getWorkspacePolicy(token, workspaceId),
    enabled: Boolean(token && workspaceId),
  });
  const costsQuery = useQuery({
    queryKey: ["workspace", workspaceId, "costs"],
    queryFn: () => getWorkspaceCosts(token, workspaceId),
    enabled: Boolean(token && workspaceId),
  });

  const persisted = usePersistedSettingsDraft({
    storageKey: settingsDraftKey(userId, workspaceId, "workspace-policy"),
    serverValue: policyQuery.data ?? null,
    selectEditable: createPolicyUpdate,
    mergeEditable: mergePolicyUpdate,
  });
  const draft = persisted.draft;

  const saveMutation = useMutation({
    mutationFn: (policy: WorkspaceAiPolicy) =>
      updateWorkspacePolicy(token, workspaceId, createPolicyUpdate(policy)),
    onSuccess: (saved) => {
      persisted.clearAfterSave();
      queryClient.setQueryData(["workspace", workspaceId, "ai-policy"], saved);
      persisted.setDraft(saved);
      void queryClient.invalidateQueries({ queryKey: ["workspace", workspaceId, "costs"] });
    },
  });

  const saved = policyQuery.data ?? null;
  const validationError = policyError(draft);
  const costs = useMemo(() => costsQuery.data?.items ?? [], [costsQuery.data?.items]);
  const costTotal = useMemo(
    () => costs.reduce((total, row) => total + row.cost, 0),
    [costs],
  );

  function update<K extends keyof WorkspaceAiPolicy>(key: K, value: WorkspaceAiPolicy[K]) {
    persisted.setDraft((current) => current ? { ...current, [key]: value } : current);
  }

  return {
    policy: draft,
    savedPolicy: saved,
    costs,
    costTotal,
    dirty: persisted.dirty,
    conflict: persisted.conflict,
    restored: persisted.restored,
    validationError,
    loading: policyQuery.isLoading || costsQuery.isLoading,
    error: policyQuery.error ?? costsQuery.error ?? saveMutation.error,
    saving: saveMutation.isPending,
    update,
    reset: persisted.reset,
    restoreLocal: persisted.restoreLocal,
    useServer: persisted.useServer,
    save: async () => {
      if (!draft || persisted.conflict || policyError(draft)) return null;
      return saveMutation.mutateAsync(draft);
    },
  };
}
