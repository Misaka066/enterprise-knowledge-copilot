import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ReparseDialog, cleaningChanges, validateChunking } from "./reparse-dialog";
import type { CleaningPreview } from "@/lib/api/types";

const HASH = "f".repeat(64);

function cleaningPreview(overrides: Partial<CleaningPreview> = {}): CleaningPreview {
  return {
    version_id: "v1",
    options_version_id: "v1",
    document_id: "doc",
    parser_name: "native_pdf",
    parser_profile: "balanced",
    parser_mismatch: false,
    current_options: { remove_repeated_edges: true, keep_hashes: [] },
    requested_options: { remove_repeated_edges: true, keep_hashes: [] },
    normalized_text_hash_now: "a",
    normalized_text_hash_after: "a",
    changed: false,
    removed_now: 2,
    removed_after: 2,
    blocks: [
      { hash: HASH, page: 1, block_index: 0, heading_path: "", chars: 9, snippet: "内部资料 请勿外传", removed_now: true, removed_after: true, kept_by_owner: false },
      { hash: HASH, page: 2, block_index: 3, heading_path: "", chars: 9, snippet: "内部资料 请勿外传", removed_now: true, removed_after: true, kept_by_owner: false },
    ],
    ...overrides,
  };
}

describe("cleaningChanges", () => {
  it("only reports fields the owner changed", () => {
    expect(cleaningChanges({ remove_repeated_edges: true, keep_hashes: [HASH] }, true, [HASH], false)).toEqual({});
    expect(cleaningChanges(undefined, false, [], false)).toEqual({ removeRepeatedEdges: false });
    expect(cleaningChanges({ remove_repeated_edges: true }, true, [HASH, HASH], true)).toEqual({ keepHashes: [HASH] });
  });
});

describe("validateChunking", () => {
  it("keeps document defaults when both fields are empty", () => {
    expect(validateChunking("", " ")).toEqual({ options: {} });
  });

  it("bounds the chunk size and the overlap relative to it", () => {
    expect(validateChunking("32", "")).toMatchObject({ error: expect.stringContaining("64–4000") });
    expect(validateChunking("300", "200")).toMatchObject({ error: expect.stringContaining("0–150") });
    expect(validateChunking("300", "40")).toEqual({ options: { chunkMaxTokens: 300, chunkOverlapTokens: 40 } });
    expect(validateChunking("", "80")).toEqual({ options: { chunkOverlapTokens: 80 } });
    // Only the overlap given: the ceiling follows the document's own chunk size, not the global maximum.
    expect(validateChunking("", "200", 300)).toMatchObject({ error: expect.stringContaining("0–150") });
    expect(validateChunking("", "260")).toMatchObject({ error: expect.stringContaining("0–250") });
    expect(validateChunking("2.5", "")).toMatchObject({ error: expect.any(String) });
  });
});

describe("ReparseDialog", () => {
  it("prefills the document's current chunking and submits the chosen profile", () => {
    const onSubmit = vi.fn();
    render(
      <ReparseDialog
        open
        filename="报销制度.pdf"
        currentOptions={{ chunking: { max_tokens: 300, overlap_tokens: 40 } }}
        busy={false}
        onClose={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    expect(screen.getByLabelText("片段长度（token）")).toHaveValue("300");
    expect(screen.getByLabelText("相邻片段重叠（token）")).toHaveValue("40");
    fireEvent.change(screen.getByLabelText("解析配置"), { target: { value: "high_accuracy" } });
    fireEvent.change(screen.getByLabelText("片段长度（token）"), { target: { value: "800" } });
    fireEvent.click(screen.getByRole("button", { name: "提交重新解析" }));

    expect(onSubmit).toHaveBeenCalledWith({ parserProfile: "high_accuracy", chunkMaxTokens: 800, chunkOverlapTokens: 40 });
  });

  it("previews the cleaning rule, lets the owner keep a block and submits only that change", async () => {
    const onSubmit = vi.fn();
    const onPreviewCleaning = vi.fn(async () => cleaningPreview());
    render(
      <ReparseDialog
        open
        filename="制度.pdf"
        currentCleaning={{ remove_repeated_edges: true, keep_count: 0 }}
        busy={false}
        onClose={vi.fn()}
        onSubmit={onSubmit}
        onPreviewCleaning={onPreviewCleaning}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "预览清洗影响" }));
    await waitFor(() => expect(screen.getByTestId("cleaning-preview-summary")).toHaveTextContent("现规则移除 2 块"));
    expect(onPreviewCleaning).toHaveBeenCalledWith({ removeRepeatedEdges: true, parserProfile: "balanced" });
    expect(screen.getAllByText(/将移除$/)).toHaveLength(2);

    fireEvent.click(screen.getByLabelText("保留第 1 页第 1 块"));
    // Both blocks share the hash, so keeping one keeps the other.
    expect(screen.getAllByText(/将保留$/)).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "提交重新解析" }));

    expect(onSubmit).toHaveBeenCalledWith({ parserProfile: "balanced", keepHashes: [HASH] });
  });

  it("sends the rule toggle without touching kept blocks and hides the preview without a callback", () => {
    const onSubmit = vi.fn();
    render(
      <ReparseDialog
        open
        filename="制度.pdf"
        currentCleaning={{ remove_repeated_edges: true, keep_count: 3 }}
        busy={false}
        onClose={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    expect(screen.queryByRole("button", { name: "预览清洗影响" })).toBeNull();
    expect(screen.getByText(/该版本已保留 3 个页边块/)).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText(/移除跨页重复的页眉\/页脚/));
    fireEvent.click(screen.getByRole("button", { name: "提交重新解析" }));

    expect(onSubmit).toHaveBeenCalledWith({ parserProfile: "balanced", removeRepeatedEdges: false });
  });

  it("lists blocks the owner already keeps so a keep can be revoked", async () => {
    const onSubmit = vi.fn();
    // The document keeps the header: the preview lists it as kept (not
    // removed) and unticking sends an empty keep list.
    const onPreviewCleaning = vi.fn().mockResolvedValue(
      cleaningPreview({
        current_options: { remove_repeated_edges: true, keep_hashes: [HASH] },
        requested_options: { remove_repeated_edges: true, keep_hashes: [HASH] },
        removed_now: 0,
        removed_after: 0,
        blocks: [
          { hash: HASH, page: 1, block_index: 0, heading_path: "", chars: 9, snippet: "内部资料 请勿外传", removed_now: false, removed_after: false, kept_by_owner: true },
        ],
      }),
    );
    render(
      <ReparseDialog
        open
        filename="制度.pdf"
        currentCleaning={{ remove_repeated_edges: true, keep_count: 1 }}
        busy={false}
        onClose={vi.fn()}
        onSubmit={onSubmit}
        onPreviewCleaning={onPreviewCleaning}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "预览清洗影响" }));
    await waitFor(() => expect(screen.getByTestId("cleaning-preview-summary")).toHaveTextContent("正文不变"));
    expect(screen.getByText(/现已保留 · 将保留$/)).toBeInTheDocument();
    const keep = screen.getByLabelText("保留第 1 页第 1 块");
    expect(keep).toBeChecked();
    fireEvent.click(keep);
    expect(screen.getByText(/现已保留 · 将移除$/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "提交重新解析" }));

    expect(onSubmit).toHaveBeenCalledWith({ parserProfile: "balanced", keepHashes: [] });
  });

  it("explains a preview that used another parser or profile", async () => {
    const onPreviewCleaning = vi.fn().mockResolvedValue(
      cleaningPreview({ parser_name: "native_pdf", parser_profile: "fast", parser_mismatch: true }),
    );
    render(
      <ReparseDialog open filename="制度.pdf" busy={false} onClose={vi.fn()} onSubmit={vi.fn()} onPreviewCleaning={onPreviewCleaning} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "预览清洗影响" }));
    await waitFor(() => expect(screen.getByTestId("cleaning-preview-summary")).toHaveTextContent("预览按 native_pdf / fast 解析"));
  });

  it("blocks invalid chunking before any request is made", () => {
    const onSubmit = vi.fn();
    render(
      <ReparseDialog open filename="faq.md" busy={false} onClose={vi.fn()} onSubmit={onSubmit} />,
    );
    fireEvent.change(screen.getByLabelText("片段长度（token）"), { target: { value: "10" } });
    fireEvent.click(screen.getByRole("button", { name: "提交重新解析" }));
    expect(screen.getByRole("alert")).toHaveTextContent("64–4000");
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("fills chunking fields via scenario presets and reveals field help tips", () => {
    const onSubmit = vi.fn();
    render(
      <ReparseDialog open filename="sop.md" busy={false} onClose={vi.fn()} onSubmit={onSubmit} />,
    );

    fireEvent.click(screen.getByRole("button", { name: /短问答 FAQ/ }));
    expect(screen.getByLabelText("片段长度（token）")).toHaveValue("300");
    expect(screen.getByLabelText("相邻片段重叠（token）")).toHaveValue("40");

    fireEvent.click(screen.getByRole("button", { name: "查看「相邻片段重叠（token）」说明" }));
    expect(screen.getByText(/仅在同一小节超长被拆分时生效/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "提交重新解析" }));
    expect(onSubmit).toHaveBeenCalledWith({
      parserProfile: "balanced",
      chunkMaxTokens: 300,
      chunkOverlapTokens: 40,
    });
  });
});
