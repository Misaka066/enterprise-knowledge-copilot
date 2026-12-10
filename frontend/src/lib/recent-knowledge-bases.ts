const STORAGE_KEY = "ekc_recent_knowledge_bases_v1";
const MAX_RECENT = 8;

function readIds(): string[] {
  if (typeof window === "undefined") return [];
  try {
    const value = JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "[]");
    if (!Array.isArray(value)) return [];
    return Array.from(
      new Set(value.filter((item): item is string => typeof item === "string" && item.length > 0)),
    ).slice(0, MAX_RECENT);
  } catch {
    return [];
  }
}

function writeIds(ids: string[]) {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(ids.slice(0, MAX_RECENT)));
  } catch {
    // 隐私模式或存储配额限制不应阻断主流程。
  }
}

export function rememberRecentKnowledgeBase(id: string): string[] {
  const next = [id, ...readIds().filter((item) => item !== id)].slice(0, MAX_RECENT);
  writeIds(next);
  return next;
}
