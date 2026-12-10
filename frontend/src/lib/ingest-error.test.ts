import { describe, expect, it } from "vitest";
import { describeIngestError } from "./ingest-error";

describe("ingest error attribution", () => {
  it.each(["provider_connection_not_ready", "provider_credential_invalid", "provider_capability_mismatch"])("attributes %s to configuration", (code) => {
    const detail = describeIngestError(code);
    expect(detail?.message).toContain("平台管理员");
    expect(detail?.message).not.toContain("检查文件");
    expect(detail?.technicalDetail).toBe(code);
  });
  it("does not blame the file for an unknown backend failure", () => {
    expect(describeIngestError("unexpected_pipeline_error")?.message).not.toContain("检查文件");
    expect(describeIngestError("FileDataError: no objects found")?.message).toContain("格式已损坏");
  });
});
