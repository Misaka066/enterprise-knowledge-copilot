"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getSettings, updateSettings } from "@/lib/api/domains/settings";
import type { AppSettings } from "@/lib/api/types";
import { createSettingsUpdate, mergeSettingsUpdate } from "./settings-drafts";
import { settingsDraftKey } from "./settings-draft-storage";
import { usePersistedSettingsDraft } from "./use-persisted-settings-draft";

export function usePlatformSettings(token: string, userId: string, enabled: boolean) {
  const queryClient = useQueryClient();
  const settingsQuery = useQuery({
    queryKey: ["platform-settings"],
    queryFn: () => getSettings(token),
    enabled: Boolean(token && enabled),
  });

  const persisted = usePersistedSettingsDraft({
    storageKey: settingsDraftKey(userId, "global", "advanced"),
    serverValue: settingsQuery.data ?? null,
    selectEditable: createSettingsUpdate,
    mergeEditable: mergeSettingsUpdate,
  });

  const saveMutation = useMutation({
    mutationFn: (settings: AppSettings) => updateSettings(token, createSettingsUpdate(settings)),
    onSuccess: (saved) => {
      persisted.clearAfterSave();
      queryClient.setQueryData(["platform-settings"], saved);
      persisted.setDraft(saved);
    },
  });

  return {
    settings: settingsQuery.data ?? null,
    draft: persisted.draft,
    setDraft: persisted.setDraft,
    dirty: persisted.dirty,
    conflict: persisted.conflict,
    restored: persisted.restored,
    loading: settingsQuery.isLoading,
    error: settingsQuery.error ?? saveMutation.error,
    saving: saveMutation.isPending,
    reset: persisted.reset,
    restoreLocal: persisted.restoreLocal,
    useServer: persisted.useServer,
    save: async () => persisted.draft && !persisted.conflict
      ? saveMutation.mutateAsync(persisted.draft)
      : null,
  };
}
