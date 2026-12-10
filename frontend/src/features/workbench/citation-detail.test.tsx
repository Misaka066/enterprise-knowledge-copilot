import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CitationDetail } from "./inspector";
import type { Citation, CitationContext } from "@/lib/api/types";

const api = vi.hoisted(() => ({ getCitationContext: vi.fn() }));

vi.mock("@/lib/api/domains/chat", () => ({ getCitationContext: api.getCitationContext }));
vi.mock("@/lib/api/domains/agent-runs", () => ({ getAgentRun: vi.fn(), decideAgentApproval: vi.fn() }));
vi.mock("@/components/app-session-provider", () => ({ useAppSession: () => ({ token: "token", user: null }) }));

const citation: Citation = {
  id: "citation-1",
  chunk_id: "chunk-5",
  source_available: true,
  chunk_seq: 5,
  document_id: "document-1",
  filename: "报销制度.md",
  version_no: 1,
  source_ref: "p1#5",
  score: 0.9,
  rerank_score: 0.9,
  snippet: "保存的片段",
  page: 1,
  heading_path: "报销 > 时限",
  knowledge_base_id: "kb-1",
  knowledge_base_name: "财务库",
};

function context(overrides: Partial<CitationContext> = {}): CitationContext {
  return {
    citation_id: "citation-1", message_id: "m", document_id: "document-1", document_version_id: "v1",
    filename: "报销制度.md", version_no: 1, knowledge_base_id: "kb-1", knowledge_base_name: "财务库",
    heading_path: "报销 > 时限", page: 1, source_ref: "p1#5", snapshot: "保存的片段",
    version_status: "current", current_version_no: 1,
    applicability: { status: "effective", effective_from: "2026-01-01", effective_until: null, superseded_by_document_id: null },
    context_available: true, unavailable_reason: "",
    blocks: [
      { chunk_id: "chunk-4", seq: 4, block_type: "text", heading_path: "报销 > 时限", page_from: 1, page_to: 1, source_ref: "", content: "前一段说明", cited: false },
      { chunk_id: "chunk-5", seq: 5, block_type: "table", heading_path: "报销 > 时限", page_from: 1, page_to: 1, source_ref: "", content: "| 类型 | 时限 |", cited: true },
    ],
    more_before: false, more_after: true, can_open_preview: true, can_download_original: false,
    ...overrides,
  };
}

function renderDetail(value: Citation = citation) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><CitationDetail citation={value} token="token" /></QueryClientProvider>);
}

describe("CitationDetail", () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows the cited block inside its section with applicability", async () => {
    api.getCitationContext.mockResolvedValue(context());
    renderDetail();
    const section = await screen.findByRole("region", { name: "引用所在章节" });
    expect(section).toHaveTextContent("前一段说明");
    expect(screen.getByText("| 类型 | 时限 |").closest("li")).toHaveAttribute("aria-current", "true");
    expect(screen.getByText("引用内容（表格）")).toBeInTheDocument();
    expect(screen.getByLabelText("适用状态")).toHaveTextContent("现行有效");
    expect(screen.getByRole("link", { name: "定位到文档" }).getAttribute("href")).toContain("chunk=chunk-5");
    expect(screen.getByText("…… 后文省略，可在文档中查看全文")).toBeInTheDocument();
    expect(api.getCitationContext).toHaveBeenCalledWith("token", "citation-1");
  });

  it("falls back to the saved snippet for a historical version", async () => {
    api.getCitationContext.mockResolvedValue(context({
      context_available: false, unavailable_reason: "historical_version", version_status: "outdated",
      current_version_no: 2, blocks: [],
    }));
    renderDetail();
    expect(await screen.findByText(/旧版本原文仅文档所有者可查看/)).toBeInTheDocument();
    expect(screen.getByRole("note")).toHaveTextContent("文档现已更新到第 2 版");
    expect(screen.getByText("保存的片段")).toBeInTheDocument();
    // Non-owners cannot open the old chunk; the link goes to the current version.
    const link = screen.getByRole("link", { name: "查看文档当前版本" });
    expect(link.getAttribute("href")).not.toContain("chunk=");
  });

  it("hides the document link when the source is deleted", async () => {
    api.getCitationContext.mockResolvedValue(context({
      context_available: false, unavailable_reason: "source_deleted", version_status: "deleted",
      applicability: null, blocks: [],
    }));
    renderDetail();
    expect(await screen.findByText(/来源文档或片段已删除/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "定位到文档" })).toBeNull();
  });

  it("uses the snapshot without a request for a streamed citation without id", () => {
    renderDetail({ ...citation, id: undefined });
    expect(screen.getByText("保存的片段")).toBeInTheDocument();
    expect(api.getCitationContext).not.toHaveBeenCalled();
  });
});
