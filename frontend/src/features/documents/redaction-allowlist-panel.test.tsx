import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { RedactionAllowlistPanel } from "./redaction-allowlist-panel";
import { describeIngestError } from "@/lib/ingest-error";
import type { KnowledgeBase } from "@/lib/api/types";

const api = vi.hoisted(() => ({
  updateKnowledgeBase: vi.fn(),
  reparseAllDocuments: vi.fn(),
}));
vi.mock("@/lib/api/domains/knowledge-bases", () => api);

const knowledgeBase = {
  id: "kb-1",
  name: "IT 知识库",
  redaction_allowlist: { email_domains: ["corp.example.com"] },
} as unknown as KnowledgeBase;

afterEach(() => vi.clearAllMocks());

describe("RedactionAllowlistPanel", () => {
  it("saves trimmed entries without blank lines", async () => {
    api.updateKnowledgeBase.mockResolvedValue({
      ...knowledgeBase,
      redaction_allowlist: { email_domains: ["corp.example.com"], ip_cidrs: ["10.0.0.0/8"], phone_numbers: [], service_accounts: [] },
    });
    const onSaved = vi.fn();
    render(<RedactionAllowlistPanel token="t" knowledgeBase={knowledgeBase} onSaved={onSaved} />);
    expect(screen.getByText("1 项")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("内网网段（IPv4）"), { target: { value: " 10.0.0.0/8 \n\n" } });
    fireEvent.click(screen.getByRole("button", { name: "保存白名单" }));
    await waitFor(() => expect(api.updateKnowledgeBase).toHaveBeenCalled());
    expect(api.updateKnowledgeBase.mock.calls[0][2]).toEqual({
      redaction_allowlist: { email_domains: ["corp.example.com"], ip_cidrs: ["10.0.0.0/8"], phone_numbers: [], service_accounts: [] },
    });
    expect(await screen.findByText(/重新解析后才会生效/)).toBeTruthy();
    expect(onSaved).toHaveBeenCalled();
  });

  it("re-parses every document only after confirmation", async () => {
    api.reparseAllDocuments.mockResolvedValue({ queued: 3, skipped: 1, job_ids: [] });
    render(<RedactionAllowlistPanel token="t" knowledgeBase={knowledgeBase} onSaved={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "按当前白名单重新解析全部文档" }));
    expect(api.reparseAllDocuments).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "开始重新解析" }));
    await waitFor(() => expect(api.reparseAllDocuments).toHaveBeenCalledWith("t", "kb-1"));
    expect(await screen.findByText(/已为 3 份文档创建重新解析任务，1 份无法重新解析已跳过/)).toBeTruthy();
  });

  it("shows the API's message when an entry is rejected", async () => {
    api.updateKnowledgeBase.mockRejectedValue(new Error("脱敏白名单的“IPv4 网段”里有无法识别的条目，或条目超过 100 个。"));
    render(<RedactionAllowlistPanel token="t" knowledgeBase={knowledgeBase} onSaved={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "保存白名单" }));
    expect(await screen.findByText(/IPv4 网段/)).toBeTruthy();
  });
});

describe("describeIngestError", () => {
  it("explains an image that needs vision", () => {
    expect(describeIngestError("vision_required: 图片没有可用的 OCR 或视觉结果")?.message).toContain("启用视觉增强");
  });
});
