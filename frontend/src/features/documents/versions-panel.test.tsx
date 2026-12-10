import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { VersionsPanel } from "./versions-panel";
import type { DocumentVersion, EvalRun, TrialRetrievalResult } from "@/lib/api/types";

function version(overrides: Partial<DocumentVersion>): DocumentVersion {
  return {
    id: "v",
    document_id: "doc-1",
    version_no: 1,
    size_bytes: 2048,
    page_count: 3,
    is_current: false,
    parser_profile: "balanced",
    parser_name: "native_pdf",
    parse_warnings: [],
    scan_status: "clean",
    scanned_at: null,
    quality_status: "passed",
    review_status: "not_required",
    index_status: "indexed",
    redaction_status: "not_needed",
    quality_score: 0.93,
    duplicate_of_version_id: null,
    reviewed_by_id: null,
    reviewed_at: null,
    review_reason: null,
    publish_status: "not_required",
    created_at: "2026-09-21T08:00:00Z",
    ...overrides,
  };
}

const current = version({ id: "v1", version_no: 1, is_current: true, publish_status: "published" });
const pending = version({
  id: "v2",
  version_no: 2,
  publish_status: "pending",
  processing_summary: { chunking: { max_tokens: 300, overlap_tokens: 40 }, correction_count: 1 },
});

const trialResult: TrialRetrievalResult = {
  version_id: "v2",
  document_id: "doc-1",
  query: "报销上限",
  preview_hits: 1,
  candidates: [
    {
      chunk_id: "c1", document_id: "doc-1", document_version_id: "v2", knowledge_base_id: "kb", seq: 4,
      score: 0.8, rerank_score: 0.91, vector_score: 0.8, keyword_score: 0.2, fusion_score: 0.5,
      heading_path: "报销 > 上限", page_from: 3, page_to: 3, snippet: "报销上限为 2000 元。", block_type: "text",
      source_ref: "page:3", from_preview_version: true,
    },
    {
      chunk_id: "c2", document_id: "doc-9", document_version_id: "v9", knowledge_base_id: "kb", seq: 1,
      score: 0.4, rerank_score: 0, vector_score: 0.4, keyword_score: 0, fusion_score: 0.2,
      heading_path: "", page_from: 0, page_to: 0, snippet: "其他文档内容。", block_type: "text",
      source_ref: "", from_preview_version: false,
    },
  ],
};

describe("VersionsPanel", () => {
  it("shows publication state and keeps acceptance actions owner-only", () => {
    const { rerender } = render(
      <VersionsPanel
        versions={[pending, current]}
        canReview={false}
        busyId=""
        onReview={vi.fn()}
        onPreview={vi.fn()}
        onPublish={vi.fn()}
        onTrial={vi.fn()}
      />,
    );

    expect(screen.getByText("线上仍使用 v1，v2 已完成索引，等待验收发布；普通用户在发布前看不到它。")).toBeInTheDocument();
    expect(screen.getByText("等待验收发布")).toBeInTheDocument();
    expect(screen.getByText("已发布")).toBeInTheDocument();
    expect(screen.getByText(/分段 300\/40 · 1 处修正/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "发布" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "试问" })).not.toBeInTheDocument();

    rerender(
      <VersionsPanel
        versions={[pending, current]}
        canReview
        busyId=""
        onReview={vi.fn()}
        onPreview={vi.fn()}
        onPublish={vi.fn()}
        onTrial={vi.fn()}
      />,
    );
    expect(screen.getByRole("button", { name: "发布" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "退回" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "试问" })).toBeInTheDocument();
  });

  it("runs a trial retrieval against the pending version and flags candidate hits", async () => {
    const onPublish = vi.fn(async () => undefined);
    const onTrial = vi.fn(async () => trialResult);
    render(
      <VersionsPanel
        versions={[pending, current]}
        canReview
        busyId=""
        onReview={vi.fn()}
        onPreview={vi.fn()}
        onPublish={onPublish}
        onTrial={onTrial}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "试问" }));
    fireEvent.change(screen.getByLabelText("样例问题"), { target: { value: " 报销上限 " } });
    fireEvent.click(screen.getByRole("button", { name: "运行检索" }));

    await waitFor(() => expect(onTrial).toHaveBeenCalledWith("v2", "报销上限"));
    expect(await screen.findByText("候选版本 v2")).toBeInTheDocument();
    expect(screen.getByText("已发布内容")).toBeInTheDocument();
    expect(screen.getByText("报销上限为 2000 元。")).toBeInTheDocument();
    expect(screen.getByText(/共 2 条结果，其中/)).toHaveTextContent("1 条来自候选版本 v2");

    fireEvent.click(screen.getByRole("button", { name: "发布" }));
    expect(onPublish).toHaveBeenCalledWith("v2", "publish");
    fireEvent.click(screen.getByRole("button", { name: "退回" }));
    expect(onPublish).toHaveBeenCalledWith("v2", "reject");
  });

  it("closes the trial panel once the version is no longer awaiting acceptance", () => {
    const { rerender } = render(
      <VersionsPanel versions={[pending, current]} canReview busyId="" onReview={vi.fn()} onPreview={vi.fn()} onPublish={vi.fn()} onTrial={vi.fn()} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "试问" }));
    expect(screen.getByLabelText("样例问题")).toBeInTheDocument();

    rerender(
      <VersionsPanel
        versions={[{ ...pending, publish_status: "published", is_current: true }, { ...current, is_current: false }]}
        canReview
        busyId=""
        onReview={vi.fn()}
        onPreview={vi.fn()}
        onPublish={vi.fn()}
        onTrial={vi.fn()}
      />,
    );
    expect(screen.queryByLabelText("样例问题")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "试问" })).not.toBeInTheDocument();
    expect(screen.getByText("曾发布，已被替代")).toBeInTheDocument();
  });

  it("warns when the candidate version is never retrieved", async () => {
    const onTrial = vi.fn(async () => ({ ...trialResult, preview_hits: 0, candidates: [trialResult.candidates[1]] }));
    render(
      <VersionsPanel
        versions={[pending]}
        canReview
        busyId=""
        onReview={vi.fn()}
        onPreview={vi.fn()}
        onPublish={vi.fn()}
        onTrial={onTrial}
      />,
    );
    expect(screen.getByText("尚无已发布版本，v2 已完成索引，等待验收发布；普通用户在发布前看不到它。")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "试问" }));
    fireEvent.change(screen.getByLabelText("样例问题"), { target: { value: "报销" } });
    fireEvent.click(screen.getByRole("button", { name: "运行检索" }));
    expect(await screen.findByText(/候选版本没有命中/)).toBeInTheDocument();
  });

  it("runs a pre-publish evaluation for the pending version and reports lost anchors", async () => {
    const previewRun = {
      id: "run-p", created_at: "2026-09-24T08:00:00Z", hit_at_k: 1, recall_at_k: 0.5,
      comparison: { baseline_available: true, deltas: { recall_at_k: -0.5 }, knowledge_changed: true },
      detail: { scoring_coverage: { questions: 3, scored: 2, unscorable: 1, unannotated: 0,
        unscorable_reasons: { anchor_quote_not_found: 1 } } },
      config: { preview: true, preview_version_ids: ["v2"] },
    } as unknown as EvalRun;
    const latest = vi.fn(async () => null);
    const run = vi.fn(async () => previewRun);
    const { rerender } = render(
      <VersionsPanel versions={[pending, current]} canReview={false} busyId="" onReview={vi.fn()} onPreview={vi.fn()}
        onPublish={vi.fn()} previewEval={{ latest, run }} />,
    );
    expect(screen.queryByRole("button", { name: "运行发布前评测" })).not.toBeInTheDocument();

    rerender(
      <VersionsPanel versions={[pending, current]} canReview busyId="" onReview={vi.fn()} onPreview={vi.fn()}
        onPublish={vi.fn()} previewEval={{ latest, run }} />,
    );
    await waitFor(() => expect(latest).toHaveBeenCalledWith("v2"));
    expect(screen.getByText("这个版本还没有做过发布前评测。")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "运行发布前评测" }));

    await waitFor(() => expect(run).toHaveBeenCalledWith("v2"));
    expect(await screen.findByText(/Recall@K 0\.500（相对最近一次正式评测 -0\.500）/)).toBeInTheDocument();
    expect(screen.getByText(/无法计分 1 题（当前版本里找不到锚点原文 1）/)).toBeInTheDocument();
    expect(screen.getByText(/发布后这些题会无法计分/)).toBeInTheDocument();
  });
});
