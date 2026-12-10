import { describe, expect, it } from "vitest";
import { applicabilityChanges } from "./applicability-dialog";
import type { Document } from "@/lib/api/types";

const document: Document = {
  id: "d1", knowledge_base_id: "kb", filename: "报销制度.md", mime_type: "text/markdown", status: "indexed",
  current_version_id: "v1", current_version_no: 1, effective_from: "2026-01-01", effective_until: null,
  supersedes_document_id: null, applicability_note: "", created_at: "", updated_at: "",
};

describe("applicabilityChanges", () => {
  it("sends only what changed and clears emptied bounds with null", () => {
    expect(applicabilityChanges(document, { effectiveFrom: "2026-01-01", effectiveUntil: "", supersedesId: "", note: "" })).toEqual({});
    expect(applicabilityChanges(document, { effectiveFrom: "", effectiveUntil: "2026-12-31", supersedesId: "d0", note: " 2026 版 " })).toEqual({
      effective_from: null,
      effective_until: "2026-12-31",
      supersedes_document_id: "d0",
      applicability_note: "2026 版",
    });
  });
});
