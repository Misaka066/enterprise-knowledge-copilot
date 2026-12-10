import { describe, expect, it } from "vitest";
import {
  applicabilityLabel,
  applicabilityLapsed,
  applicabilityPeriod,
  citationNeedsRecheck,
  conflictingCitationFiles,
  verificationNote,
  versionStatusText,
} from "./evidence";
import type { Citation } from "@/lib/api/types";

const citation: Citation = {
  chunk_id: "c", source_available: true, chunk_seq: 1, document_id: "d", filename: "f.md",
  version_no: 1, source_ref: "", score: 1, rerank_score: 1, snippet: "s", page: 1,
  heading_path: "", knowledge_base_id: "kb", knowledge_base_name: "库",
};

describe("evidence wording", () => {
  it("describes applicability status and period", () => {
    expect(applicabilityLabel("not_yet_effective")).toBe("尚未生效");
    const applicability = { status: "effective" as const, effective_from: "2026-01-01", effective_until: "2026-12-31", superseded_by_document_id: null };
    expect(applicabilityPeriod(applicability)).toBe("适用期 2026-01-01 至 2026-12-31");
    expect(applicabilityPeriod({ ...applicability, effective_until: null })).toBe("自 2026-01-01 起适用");
    expect(applicabilityLapsed(applicability)).toBe(false);
    expect(applicabilityLapsed({ ...applicability, status: "superseded" })).toBe(true);
  });

  it("explains outdated and deleted sources", () => {
    expect(versionStatusText({ version_status: "outdated", version_no: 1, current_version_no: 3 })).toBe("引用的是第 1 版，文档现已更新到第 3 版");
    expect(versionStatusText({ version_status: "deleted", version_no: 1, current_version_no: null })).toContain("已删除");
    expect(versionStatusText({ version_status: "current", version_no: 1, current_version_no: 1 })).toBe("");
    expect(versionStatusText({ version_status: "outdated", version_no: 1, current_version_no: null })).toContain("没有正在使用的版本");
  });

  it("flags citations to re-check", () => {
    expect(citationNeedsRecheck(citation)).toBe(false);
    expect(citationNeedsRecheck({ ...citation, version_status: "outdated" })).toBe(true);
    expect(citationNeedsRecheck({ ...citation, applicability: { status: "expired", effective_from: null, effective_until: "2020-01-01", superseded_by_document_id: null } })).toBe(true);
  });

  it("names cited files that look like unlinked versions of one matter", () => {
    const a = { ...citation, document_id: "doc-a", filename: "报销制度2025.pdf", possible_conflict_document_ids: ["doc-b"] };
    const b = { ...citation, document_id: "doc-b", filename: "报销制度2026.pdf", possible_conflict_document_ids: ["doc-a"] };
    expect(conflictingCitationFiles([a, b, { ...a, chunk_id: "chunk-2" }])).toEqual(["报销制度2025.pdf", "报销制度2026.pdf"]);
    // A flag pointing at a document this answer does not cite (e.g. the
    // citation was hidden) does not warn.
    expect(conflictingCitationFiles([a])).toEqual([]);
    expect(conflictingCitationFiles([citation])).toEqual([]);
  });

  it("words the verification note after what actually ran", () => {
    expect(verificationNote({ verification_status: "unsupported", verification_reason: "no_context", verification_mode: null })).toContain("未区分检索为空");
    expect(verificationNote({ verification_status: "supported", verification_reason: "llm_claims_supported:1/1", verification_mode: "dev_rules" })).toContain("本地规则模拟");
    expect(verificationNote({ verification_status: "supported", verification_reason: "llm_claims_supported:1/1" })).toContain("未保存核验方式");
    expect(verificationNote({ verification_status: "unsupported", verification_reason: "answer_not_grounded" })).toContain("已取得候选资料");
    expect(verificationNote({ verification_status: "supported", verification_reason: "llm_claims_supported:2/2", verification_mode: "llm_batch" })).toContain("模型已逐条核对");
    const citationOnly = verificationNote({ verification_status: "supported", verification_reason: "valid_citation" });
    expect(citationOnly).toContain("未逐条核对");
    expect(citationOnly).not.toContain("逐条核对：");
    expect(verificationNote({ verification_status: "unsupported", verification_reason: "no_context", verification_mode: "not_run" })).toContain("本轮未检索到可用资料");
    expect(verificationNote({ verification_status: "partial", verification_reason: "coverage_incomplete" })).toBe("");
    expect(verificationNote({ verification_status: null, verification_reason: null })).toBe("");
  });
});
