import type { ApplicabilityStatus, Citation, DocumentApplicability, Message } from "@/lib/api/types";

// I-07: labels mirror backend/app/retrieval/applicability.py statuses.
const APPLICABILITY_LABELS: Record<ApplicabilityStatus, string> = {
  unspecified: "未设适用期",
  effective: "现行有效",
  not_yet_effective: "尚未生效",
  expired: "已失效",
  superseded: "已被替代",
};

export function applicabilityLabel(status: ApplicabilityStatus): string {
  return APPLICABILITY_LABELS[status] ?? status;
}

/** True when the document's rule is not served today. */
export function applicabilityLapsed(applicability?: DocumentApplicability | null): boolean {
  return Boolean(applicability && !["unspecified", "effective"].includes(applicability.status));
}

export function applicabilityPeriod(applicability?: DocumentApplicability | null): string {
  if (!applicability) return "";
  const from = applicability.effective_from;
  const until = applicability.effective_until;
  if (from && until) return `适用期 ${from} 至 ${until}`;
  if (from) return `自 ${from} 起适用`;
  if (until) return `适用至 ${until}`;
  return "";
}

export function versionStatusText(citation: Pick<Citation, "version_status" | "version_no" | "current_version_no">): string {
  if (citation.version_status === "deleted") return "来源已删除，仅保留回答时的片段";
  if (citation.version_status === "outdated") {
    return citation.current_version_no
      ? `引用的是第 ${citation.version_no} 版，文档现已更新到第 ${citation.current_version_no} 版`
      : `引用的是第 ${citation.version_no} 版，文档目前没有正在使用的版本`;
  }
  return "";
}

/** A citation the reader should re-check: its version moved on, its source is gone, or its rule no longer applies. */
export function citationNeedsRecheck(citation: Citation): boolean {
  return (citation.version_status ?? "current") !== "current" || applicabilityLapsed(citation.applicability);
}

/**
 * I-07: files an answer cites that look like versions of one matter with no
 * replacement link between them. The answer may draw on both; say so rather
 * than let them blend silently.
 */
export function conflictingCitationFiles(citations: Citation[]): string[] {
  const cited = new Set(citations.map((citation) => citation.document_id));
  const files = new Map<string, string>();
  for (const citation of citations) {
    const others = (citation.possible_conflict_document_ids ?? []).filter((id) => cited.has(id));
    if (others.length) files.set(citation.document_id, citation.filename);
  }
  return [...files.values()];
}

// U-02: what the persisted verification outcome means for the reader, worded
// to match what actually ran (backend/app/rag/verifier.py): llm_claims_* is a
// per-claim check, valid_citation only checked that citations point at
// retrieved sources. The partial case keeps its own banner in AssistantMessage.
const UNSUPPORTED_NOTES: Record<string, string> = {
  no_context: "本轮未检索到可用资料；请核对知识库范围，这不代表整个知识库不存在相关内容。",
  answer_not_grounded: "已取得候选资料，但本轮未能确认回答依据；请核对相关文档或补充问题条件。",
  coverage_incomplete: "资料只覆盖了问题的一部分，未能给出完整回答。",
  missing_or_invalid_citation: "回答无法对应到检索到的来源，已不予采用。",
};

export function verificationNote(message: Pick<Message, "verification_status" | "verification_reason" | "verification_mode">): string {
  const reason = message.verification_reason ?? "";
  if (reason === "citation_source_changed") return "生成期间部分来源发生变化，请重新提问核对依据。";
  if (reason === "no_context" && !message.verification_mode) return "这条历史回答记录为拒答，未区分检索为空与有候选但未确认答案；请核对相关文档。";
  if (message.verification_mode === "dev_rules") return `本轮使用本地规则模拟核验，不代表真实模型核验质量；${message.verification_status === "unsupported" ? "本轮未能确认回答，请核对相关文档。" : "请点开来源自行确认。"}`;
  if (message.verification_status === "supported") {
    if (message.verification_mode === "llm_batch") return "模型已逐条核对：结论均能在所列来源中找到依据，仍请核对适用条件。";
    if (reason === "valid_citation") return "已检查引用：回答引用了检索到的来源，未逐条核对结论，请点开来源自行确认。";
    if (reason.startsWith("llm_claims_")) return "历史记录未保存核验方式，请点开来源自行确认。";
    return "";
  }
  if (message.verification_status === "unsupported") {
    if (reason.startsWith("llm_claims_")) return "回答中的结论在来源中找不到依据，已不予采用。";
    return UNSUPPORTED_NOTES[reason] ?? "";
  }
  return "";
}
