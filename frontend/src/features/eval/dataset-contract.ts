export function caseRequiresSnapshot(
  c: Record<string, unknown>,
  defaultKind = "rag",
): boolean {
  const kind = typeof c.kind === "string" ? c.kind : defaultKind;
  if (kind === "rag") return true;
  if (kind === "agent") {
    if (c.knowledge_mode === "snapshot") return true;
    if (Array.isArray(c.turns)) {
      return c.turns.some(
        (t) =>
          Boolean(
            t &&
              typeof t === "object" &&
              (t as Record<string, unknown>).knowledge_mode === "snapshot",
          ),
      );
    }
  }
  return false;
}

export function datasetRequiresSnapshot(
  kind: string,
  cases?: Record<string, unknown>[],
): boolean {
  if (kind === "rag" || kind === "mixed") return true;
  return (cases ?? []).some(
    (c) => Boolean(c && typeof c === "object" && caseRequiresSnapshot(c, kind)),
  );
}

export function draftContainsDerivedSamples(
  cases?: Record<string, unknown>[],
): boolean {
  return (cases ?? []).some(
    (c) =>
      Boolean(
        c &&
          typeof c === "object" &&
          (c.source_sample_id ||
            c.source_message_id ||
            c.feedback_case_id ||
            (typeof c.case_id === "string" && c.case_id.startsWith("sample:"))),
      ),
  );
}
