import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PreviewPanel } from "./preview-panel";
import type { ParsePreview, ParsePreviewBlock } from "@/lib/api/types";

function block(seq: number, content: string, overrides: Partial<ParsePreviewBlock> = {}): ParsePreviewBlock {
  return {
    chunk_id: `chunk-${seq}`,
    seq,
    block_type: "text",
    asset_id: null,
    heading_path: "报销 > 上限",
    page_from: 3,
    page_to: 3,
    parser_name: "native_pdf",
    parse_confidence: 0.98,
    source_ref: "page:3",
    snippet: content.slice(0, 500),
    content,
    content_hash: `hash-${seq}`,
    char_start: seq * 100,
    char_end: seq * 100 + content.length,
    token_count: 40,
    corrected: false,
    ...overrides,
  };
}

const longContent = "报销上限说明。".repeat(120);

const preview: ParsePreview = {
  document_id: "doc-1",
  document_version_id: "version-2",
  parser_profile: "balanced",
  parser_name: "native_pdf",
  warnings: [],
  page_count: 12,
  chunk_count: 120,
  asset_count: 0,
  parsers: ["native_pdf"],
  blocks: [
    block(50, "报销上限为 200 元。"),
    block(51, longContent, { corrected: true }),
  ],
  offset: 50,
  limit: 50,
  has_more: true,
  version_no: 2,
  is_current: false,
  index_status: "indexed",
  review_status: "not_required",
  publish_status: "pending",
  processing_options: { chunking: { max_tokens: 300, overlap_tokens: 40 } },
  corrections: { applied: 1, unapplied: 0 },
};

describe("PreviewPanel", () => {
  it("pages through the whole version and exposes full content on demand", () => {
    const onPage = vi.fn();
    render(<PreviewPanel preview={preview} assets={[]} targetChunkId="" canCorrect={false} onPage={onPage} />);

    expect(screen.getByText("第 51–52 个片段，共 120 个")).toBeInTheDocument();
    expect(screen.getByText("已索引，等待验收发布")).toBeInTheDocument();
    expect(screen.getByText("分段：300 token / 重叠 40")).toBeInTheDocument();
    expect(screen.getByText("修正：已应用 1")).toBeInTheDocument();
    expect(screen.getByText("已修正")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(onPage).toHaveBeenCalledWith(100);
    fireEvent.click(screen.getByRole("button", { name: "上一页" }));
    expect(onPage).toHaveBeenCalledWith(0);

    // The 501st character and beyond are reachable without a second request.
    expect(screen.queryByText(longContent)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: `展开全文（${longContent.length} 字）` }));
    expect(screen.getByText(longContent)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "修正此片段" })).not.toBeInTheDocument();
  });

  it("labels a formerly published version that a newer one replaced", () => {
    render(
      <PreviewPanel
        preview={{ ...preview, publish_status: "published", is_current: false }}
        assets={[]}
        targetChunkId=""
        canCorrect={false}
        onPage={vi.fn()}
      />,
    );
    expect(screen.getByText("曾发布，已被更新版本替代")).toBeInTheDocument();
  });

  it("disables paging at the last page", () => {
    render(
      <PreviewPanel
        preview={{ ...preview, offset: 100, has_more: false, blocks: [block(100, "最后一段。")] }}
        assets={[]}
        targetChunkId=""
        canCorrect={false}
        onPage={vi.fn()}
      />,
    );
    expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "上一页" })).toBeEnabled();
  });

  it("lets an owner correct chunks in place and submits them with a reason", async () => {
    const onSubmitCorrections = vi.fn(async () => ({ version_no: 3 }));
    render(
      <PreviewPanel
        preview={preview}
        assets={[]}
        targetChunkId=""
        canCorrect
        onPage={vi.fn()}
        onSubmitCorrections={onSubmitCorrections}
      />,
    );

    expect(screen.getByRole("button", { name: "提交修正并生成新版本" })).toBeDisabled();
    fireEvent.click(screen.getAllByRole("button", { name: "修正此片段" })[0]);
    const editor = screen.getByLabelText("修正后的内容");
    expect(editor).toHaveValue("报销上限为 200 元。");
    fireEvent.change(editor, { target: { value: "报销上限为 2000 元。" } });
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));

    expect(screen.getByText("待提交修正")).toBeInTheDocument();
    expect(screen.getByText("报销上限为 2000 元。")).toBeInTheDocument();
    expect(screen.getByText(/已修改 1 个片段/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "提交修正并生成新版本" }));
    fireEvent.change(screen.getByLabelText("修正说明"), { target: { value: "原文第 3 页写明 2000 元" } });
    fireEvent.click(screen.getByRole("button", { name: "提交" }));

    await waitFor(() => expect(onSubmitCorrections).toHaveBeenCalledWith(
      [{ chunk_id: "chunk-50", content: "报销上限为 2000 元。" }],
      "原文第 3 页写明 2000 元",
    ));
    await waitFor(() => expect(screen.queryByText("待提交修正")).not.toBeInTheDocument());
    // The preview now shows a superseded parse: editing closes until a newer
    // version is opened, so a second submission cannot fork the lineage.
    expect(screen.getByText(/修正已提交并生成 v3/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "修正此片段" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "提交修正并生成新版本" })).not.toBeInTheDocument();
  });

  it("drops an edit that equals the original text", () => {
    render(
      <PreviewPanel
        preview={preview}
        assets={[]}
        targetChunkId=""
        canCorrect
        onPage={vi.fn()}
        onSubmitCorrections={vi.fn(async () => undefined)}
      />,
    );
    fireEvent.click(screen.getAllByRole("button", { name: "修正此片段" })[0]);
    fireEvent.change(screen.getByLabelText("修正后的内容"), { target: { value: "  报销上限为 200 元。 " } });
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    expect(screen.queryByText("待提交修正")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "提交修正并生成新版本" })).toBeDisabled();
  });

  it("lists locatable structure findings, pages to the chunk and summarises cleaning", () => {
    const onPage = vi.fn();
    const withFindings: ParsePreview = {
      ...preview,
      cleaning: { removed_repeated_blocks: 2, removed_pages: [1, 2], kept_by_owner: ["a".repeat(64)], options: { remove_repeated_edges: true } },
      structure: {
        counts: { table_ragged_rows: 1, sentence_cut_off: 1, empty_page: 1 },
        findings: [
          { code: "table_ragged_rows", block_index: 7, page: 4, heading_path: "报销标准", source_ref: "", char_start: 900, char_end: 960, detail: { header_columns: 3, ragged_rows: 2 }, chunk_seq: 9, evidence: "loss" },
          { code: "sentence_cut_off", block_index: 40, page: 3, heading_path: "报销 > 上限", source_ref: "", char_start: 5010, char_end: 5030, detail: { ending: "不", next_page: 4, next_heading_differs: true }, chunk_seq: 50, evidence: "hint" },
          { code: "empty_page", block_index: -1, page: 9, heading_path: "", source_ref: "", char_start: -1, char_end: -1, detail: {}, chunk_seq: null },
        ],
      },
    };
    render(<PreviewPanel preview={withFindings} assets={[]} targetChunkId="" canCorrect={false} onPage={onPage} />);

    expect(screen.getByTestId("cleaning-summary")).toHaveTextContent("移除了 2 个跨页重复的页眉/页脚块（第 1、2 页），owner 指定保留 1 块");
    expect(screen.getByText("结构检查发现 3 处需要核对")).toBeInTheDocument();
    expect(screen.getByText("表格行列数不一致")).toBeInTheDocument();
    expect(screen.getByText("表头 3 列，2 行列数不同")).toBeInTheDocument();
    expect(screen.getByText("整页无文字")).toBeInTheDocument();
    // Only findings that are evidence of lost content carry the badge.
    expect(screen.getAllByText("可能丢失内容")).toHaveLength(1);
    // A page-only finding has no chunk to open.
    expect(screen.getAllByRole("button", { name: /定位片段/ })).toHaveLength(2);

    // Finding on another page: the panel asks for that page.
    fireEvent.click(screen.getByRole("button", { name: "定位片段 #9" }));
    expect(onPage).toHaveBeenCalledWith(0);
    // Finding on the current page: no request, the chunk is highlighted.
    fireEvent.click(screen.getByRole("button", { name: "定位片段 #50" }));
    expect(onPage).toHaveBeenCalledTimes(1);
    expect(document.getElementById("chunk-chunk-50")?.className).toContain("ring-brand-300");
  });

  it("reports a switched-off cleaning rule", () => {
    const withCleaningOff: ParsePreview = { ...preview, cleaning: { removed_repeated_blocks: 0, options: { remove_repeated_edges: false, keep_hashes: [] } } };
    render(<PreviewPanel preview={withCleaningOff} assets={[]} targetChunkId="" canCorrect={false} onPage={vi.fn()} />);
    expect(screen.getByTestId("cleaning-summary")).toHaveTextContent("已关闭跨页页眉页脚移除");
    expect(screen.queryByText(/结构检查发现/)).toBeNull();
  });
});
