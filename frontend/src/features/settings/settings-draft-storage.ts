const SETTINGS_DRAFT_PREFIX = "rag.settings-draft.v1";

export type StoredSettingsDraft<T extends object> = {
  version: 1;
  baseline: T;
  draft: T;
  updatedAt: string;
};

function storageAvailable() {
  return typeof window !== "undefined" && Boolean(window.sessionStorage);
}

function encoded(value: string) {
  return encodeURIComponent(value);
}

export function settingsDraftKey(
  userId: string,
  workspaceId: string,
  category: "workspace-policy" | "advanced",
) {
  if (!userId || !workspaceId) return "";
  return `${SETTINGS_DRAFT_PREFIX}:${encoded(userId)}:${encoded(workspaceId)}:${category}`;
}

export function readSettingsDraft<T extends object>(key: string): StoredSettingsDraft<T> | null {
  if (!key || !storageAvailable()) return null;
  const raw = window.sessionStorage.getItem(key);
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as Partial<StoredSettingsDraft<T>>;
    if (
      parsed.version !== 1
      || !parsed.baseline
      || typeof parsed.baseline !== "object"
      || Array.isArray(parsed.baseline)
      || !parsed.draft
      || typeof parsed.draft !== "object"
      || Array.isArray(parsed.draft)
    ) {
      window.sessionStorage.removeItem(key);
      return null;
    }
    return parsed as StoredSettingsDraft<T>;
  } catch {
    window.sessionStorage.removeItem(key);
    return null;
  }
}

export function writeSettingsDraft<T extends object>(
  key: string,
  baseline: T,
  draft: T,
) {
  if (!key || !storageAvailable()) return;
  const value: StoredSettingsDraft<T> = {
    version: 1,
    baseline,
    draft,
    updatedAt: new Date().toISOString(),
  };
  window.sessionStorage.setItem(key, JSON.stringify(value));
}

export function clearSettingsDraft(key: string) {
  if (!key || !storageAvailable()) return;
  window.sessionStorage.removeItem(key);
}

export function clearSettingsDraftsForUser(userId: string) {
  if (!userId || !storageAvailable()) return;
  const prefix = `${SETTINGS_DRAFT_PREFIX}:${encoded(userId)}:`;
  for (let index = window.sessionStorage.length - 1; index >= 0; index -= 1) {
    const key = window.sessionStorage.key(index);
    if (key?.startsWith(prefix)) window.sessionStorage.removeItem(key);
  }
}
