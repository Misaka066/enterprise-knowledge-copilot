"use client";

import { type ReactNode, useEffect, useMemo, useState } from "react";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { TextInputDialog } from "@/components/ui/text-input-dialog";
import type { DocumentAsset, ParsePreview, ParsePreviewBlock, StructureFinding } from "@/lib/api/types";
import { publishStatusLabel } from "@/lib/status-labels";

export type CorrectionItem = { chunk_id: string; content: string };

type PreviewPanelProps = {
  preview: ParsePreview;
  assets: DocumentAsset[];
  targetChunkId: string;
  loading?: boolean;
  canCorrect: boolean;
  onPage: (offset: number) => Promise<void> | void;
  onSubmitCorrections?: (items: CorrectionItem[], reason: string) => Promise<{ version_no: number } | void>;
};

const INLINE_CONTENT_CHARS = 500;
const STRUCTURE_FINDINGS_SHOWN = 30;

const structureLabels: Record<string, string> = {
  table_ragged_rows: "表格行列数不一致",
  table_empty_header: "表格表头为空",
  table_row_count_mismatch: "表格行数少于原表",
  list_numbering_gap: "条目编号跳号",
  unbalanced_brackets: "括号/引号未闭合",
  sentence_cut_off: "句子在块边界被截断",
  heading_depth_jump: "标题层级跳跃",
  empty_page: "整页无文字",
};

export function structureFindingLabel(code: string): string {
  return structureLabels[code] ?? code;
}

export function structureFindingDetail(finding: StructureFinding): string {
  const detail = finding.detail ?? {};
  switch (finding.code) {
    case "table_ragged_rows":
      return `表头 ${detail.header_columns} 列，${detail.ragged_rows} 行列数不同`;
    case "table_row_count_mismatch":
      return `原表 ${detail.declared_rows} 行，正文只有 ${detail.text_rows} 行`;
    case "list_numbering_gap":
      return `期望 ${detail.expected}，实际 ${detail.found}`;
    case "unbalanced_brackets": {
      const parts: string[] = [];
      if (detail.unclosed) parts.push(`${detail.unclosed} 个未闭合`);
      if (detail.unopened) parts.push(`${detail.unopened} 个多余的右括号`);
      if (detail.quotes) parts.push("引号数量不匹配");
      return parts.join("，");
    }
    case "sentence_cut_off":
      return `以“${detail.ending}”结尾${detail.next_heading_differs ? "，下一块已是另一标题" : ""}${detail.next_page ? `，下一块在第 ${detail.next_page} 页` : ""}`;
    case "heading_depth_jump":
      return `从 ${detail.from_depth} 级直接到 ${detail.to_depth} 级`;
    default:
      return "";
  }
}

function parseMarkdownTableCells(line: string): string[] {
  const trimmed = line.trim();
  if (!trimmed.includes("|")) return [];
  const cells = trimmed.split(/(?<!\\)\|/);
  if (cells[0] === "") cells.shift();
  if (cells[cells.length - 1] === "") cells.pop();
  return cells.map((cell) => cell.trim().replace(/\\\|/g, "|"));
}

function PreviewChunkContent({ text }: { text: string }) {
  const lines = text.split("\n");
  const hasPipeTable = lines.some((line, idx) => {
    const header = parseMarkdownTableCells(line);
    const sep = parseMarkdownTableCells(lines[idx + 1] ?? "");
    return header.length >= 2 && sep.length === header.length && sep.every((cell) => /^:?-{3,}:?$/.test(cell));
  });
  if (!hasPipeTable) {
    return <p className="mt-2 whitespace-pre-wrap text-sm leading-6 text-slate-700">{text}</p>;
  }
  const nodes: ReactNode[] = [];
  let textBuffer: string[] = [];
  const flushText = (key: string) => {
    if (!textBuffer.length) return;
    nodes.push(<p key={key} className="whitespace-pre-wrap text-sm leading-6 text-slate-700">{textBuffer.join("\n")}</p>);
    textBuffer = [];
  };
  for (let i = 0; i < lines.length; i += 1) {
    const header = parseMarkdownTableCells(lines[i]);
    const sep = parseMarkdownTableCells(lines[i + 1] ?? "");
    if (header.length >= 2 && sep.length === header.length && sep.every((cell) => /^:?-{3,}:?$/.test(cell))) {
      flushText(`txt-${i}`);
      const rows: string[][] = [];
      let next = i + 2;
      while (next < lines.length) {
        const row = parseMarkdownTableCells(lines[next]);
        if (row.length !== header.length) break;
        rows.push(row);
        next += 1;
      }
      nodes.push(
        <div key={`tbl-${i}`} className="app-scroller max-w-full overflow-x-auto rounded-lg border border-slate-200">
          <table className="w-full min-w-[24rem] border-collapse text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50">
              <tr>{header.map((cell, ci) => <th key={ci} scope="col" className="px-2.5 py-2 font-medium text-slate-900">{cell}</th>)}</tr>
            </thead>
            <tbody className="divide-y divide-slate-200 bg-white">
              {rows.map((row, ri) => <tr key={ri}>{row.map((cell, ci) => <td key={ci} className="px-2.5 py-2 align-top text-slate-700">{cell}</td>)}</tr>)}
            </tbody>
          </table>
        </div>,
      );
      i = next - 1;
      continue;
    }
    textBuffer.push(lines[i]);
  }
  flushText("txt-end");
  return <div className="mt-2 space-y-2.5">{nodes}</div>;
}

function versionStatusText(preview: ParsePreview) {
  if (preview.is_current) return "当前发布版本";
  if (preview.publish_status === "pending") return "已索引，等待验收发布";
  if (preview.review_status === "pending") return "候选版本，等待复核";
  if (preview.publish_status === "published") return "曾发布，已被更新版本替代";
  return publishStatusLabel(preview.publish_status);
}

export function PreviewPanel({
  preview,
  assets,
  targetChunkId,
  loading = false,
  canCorrect,
  onPage,
  onSubmitCorrections,
}: PreviewPanelProps) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [editingId, setEditingId] = useState("");
  const [editingText, setEditingText] = useState("");
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [reasonOpen, setReasonOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const [submittedVersionNo, setSubmittedVersionNo] = useState<number | null>(null);

  // Corrections belong to one version; switching versions discards unsent edits.
  useEffect(() => {
    setDrafts({});
    setEditingId("");
    setExpanded({});
    setSubmittedVersionNo(null);
  }, [preview.document_version_id]);

  const draftCount = Object.keys(drafts).length;
  const pageStart = preview.offset + 1;
  const pageEnd = preview.offset + preview.blocks.length;
  const chunking = preview.processing_options?.chunking;
  const correctionsApplied = preview.corrections?.applied ?? 0;
  const correctionsUnapplied = preview.corrections?.unapplied ?? 0;
  const canGoBack = preview.offset > 0;
  const canGoForward = preview.has_more;
  const editingAllowed = canCorrect && Boolean(onSubmitCorrections) && submittedVersionNo === null;

  const blocks = useMemo(() => preview.blocks, [preview.blocks]);
  const findings = useMemo(() => preview.structure?.findings ?? [], [preview.structure]);
  const cleaningRemoved = preview.cleaning?.removed_repeated_blocks ?? 0;
  const cleaningPages = preview.cleaning?.removed_pages ?? [];
  const cleaningKept = preview.cleaning?.kept_by_owner?.length ?? 0;
  const cleaningOff = preview.cleaning?.options?.remove_repeated_edges === false;
  const [focusSeq, setFocusSeq] = useState<number | null>(null);

  // A located finding highlights its chunk once that page is on screen.
  useEffect(() => {
    if (focusSeq === null) return;
    const block = preview.blocks.find((item) => item.seq === focusSeq);
    if (!block) return;
    document.getElementById(`chunk-${block.chunk_id}`)?.scrollIntoView?.({ block: "center" });
  }, [focusSeq, preview.blocks]);

  function locateFinding(finding: StructureFinding) {
    if (finding.chunk_seq == null) return;
    setFocusSeq(finding.chunk_seq);
    const offset = Math.floor(finding.chunk_seq / preview.limit) * preview.limit;
    if (offset !== preview.offset) void onPage(offset);
  }

  function beginEdit(block: ParsePreviewBlock) {
    setEditingId(block.chunk_id);
    setEditingText(drafts[block.chunk_id] ?? block.content);
    setSubmitError("");
  }

  function saveEdit(block: ParsePreviewBlock) {
    const next = editingText.trim();
    setDrafts((current) => {
      const copy = { ...current };
      if (!next || next === block.content) delete copy[block.chunk_id];
      else copy[block.chunk_id] = next;
      return copy;
    });
    setEditingId("");
  }

  function discardDraft(chunkId: string) {
    setDrafts((current) => {
      const copy = { ...current };
      delete copy[chunkId];
      return copy;
    });
    if (editingId === chunkId) setEditingId("");
  }

  async function submitCorrections(reason: string) {
    if (!onSubmitCorrections || draftCount === 0) return;
    setSubmitting(true);
    setSubmitError("");
    try {
      const result = await onSubmitCorrections(
        Object.entries(drafts).map(([chunk_id, content]) => ({ chunk_id, content })),
        reason,
      );
      setDrafts({});
      setEditingId("");
      // This preview now shows a superseded parse; further edits would fork
      // the lineage, so editing stays closed until a newer version is opened.
      setSubmittedVersionNo(result && typeof result.version_no === "number" ? result.version_no : 0);
      setReasonOpen(false);
    } catch (error) {
      setSubmitError(error instanceof Error ? error.message : "提交修正失败");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="min-w-0 space-y-4 [overflow-wrap:anywhere]">
      <div className="flex flex-wrap gap-x-5 gap-y-2 text-sm text-slate-700">
        <span>版本：<strong className="font-medium text-slate-950">v{preview.version_no}</strong></span>
        <span>{versionStatusText(preview)}</span>
        <span>解析器：<strong className="font-medium text-slate-950">{preview.parser_name || "native"}</strong></span>
        <span>配置：<strong className="font-medium text-slate-950">{preview.parser_profile}</strong></span>
        <span>{preview.page_count} 页</span><span>{preview.chunk_count} 个片段</span><span>{assets.length} 个衍生资产</span>
        {chunking ? <span>分段：{chunking.max_tokens} token / 重叠 {chunking.overlap_tokens}</span> : <span>分段：全局默认</span>}
        {correctionsApplied || correctionsUnapplied ? (
          <span>修正：已应用 {correctionsApplied}{correctionsUnapplied ? `，${correctionsUnapplied} 处未匹配到原文` : ""}</span>
        ) : null}
      </div>
      {preview.route ? <div className="rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs text-slate-700">
        <div className="flex flex-wrap gap-x-4 gap-y-1">
          <span>自动路由：<strong className="font-medium text-slate-950">{preview.route.selected_engine}</strong></span>
          <span>质量：<strong className={`font-medium ${preview.route.quality_status === "passed" ? "text-emerald-700" : "text-amber-700"}`}>{preview.route.quality_status}</strong></span>
          {preview.route.quality_score != null ? <span>分数：{preview.route.quality_score.toFixed(2)}</span> : null}
          {preview.route.complex_pages.length ? <span>复杂页：{preview.route.complex_pages.join(", ")}</span> : null}
          {preview.route.fallback_engine ? <span>回退：{preview.route.fallback_engine}</span> : null}
        </div>
        {preview.route.route_reasons.length ? <p className="mt-1">原因：{preview.route.route_reasons.join("、")}</p> : null}
      </div> : null}
      {preview.warnings.length ? <Alert variant="warning">{preview.warnings.join("；")}</Alert> : null}
      {cleaningRemoved > 0 || cleaningKept > 0 || cleaningOff ? (
        <p className="text-xs text-slate-600" data-testid="cleaning-summary">
          清洗：{cleaningOff ? "已关闭跨页页眉页脚移除" : `移除了 ${cleaningRemoved} 个跨页重复的页眉/页脚块${cleaningPages.length ? `（第 ${cleaningPages.join("、")} 页）` : ""}`}
          {cleaningKept ? `，owner 指定保留 ${cleaningKept} 块` : ""}。要调整规则，请在文档菜单中选择“重新解析”并预览清洗影响。
        </p>
      ) : null}
      {findings.length ? (
        <details className="rounded-lg border border-amber-200 bg-amber-50/60 p-3 text-xs text-slate-800" open>
          <summary className="cursor-pointer font-medium text-amber-900">
            结构检查发现 {findings.length} 处需要核对{preview.structure?.truncated ? "（仅显示前 200 处）" : ""}
          </summary>
          <p className="mt-1 text-slate-600">这些是提取结果可能与原文不一致的位置，不是最终结论；标为“可能丢失内容”的会让版本进入待复核，其余只是校对提示。请到对应片段与原文比对，必要时就地修正。</p>
          <ul className="mt-2 space-y-1.5" aria-label="结构检查结果">
            {findings.slice(0, STRUCTURE_FINDINGS_SHOWN).map((finding, index) => (
              <li key={`${finding.code}-${finding.block_index}-${finding.page}-${index}`} className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <span className="min-w-0 font-medium">{structureFindingLabel(finding.code)}</span>
                {finding.evidence === "loss" ? (
                  <span className="rounded bg-amber-200/80 px-1 text-[11px] font-medium text-amber-950">可能丢失内容</span>
                ) : null}
                {finding.page ? <span>第 {finding.page} 页</span> : null}
                {finding.heading_path ? <span className="min-w-0 text-slate-600">{finding.heading_path}</span> : null}
                {structureFindingDetail(finding) ? <span className="min-w-0 text-slate-600">{structureFindingDetail(finding)}</span> : null}
                {finding.chunk_seq != null ? (
                  <button
                    type="button"
                    className="rounded border border-amber-300 bg-white px-1.5 py-0.5 font-medium text-amber-900 hover:bg-amber-100 disabled:opacity-50"
                    disabled={loading}
                    onClick={() => locateFinding(finding)}
                  >
                    定位片段 #{finding.chunk_seq}
                  </button>
                ) : null}
              </li>
            ))}
          </ul>
          {findings.length > STRUCTURE_FINDINGS_SHOWN ? <p className="mt-1 text-slate-600">还有 {findings.length - STRUCTURE_FINDINGS_SHOWN} 处未列出。</p> : null}
        </details>
      ) : null}
      {submittedVersionNo !== null ? (
        <Alert variant="info">
          修正已提交{submittedVersionNo ? `并生成 v${submittedVersionNo}` : ""}，正在重新索引。当前预览仍是提交前的版本，已停止继续修正；请在版本记录中打开新版本继续校对。
        </Alert>
      ) : null}

      <nav aria-label="片段分页" className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-600">
        <span>
          {preview.chunk_count === 0 ? "没有片段" : `第 ${pageStart}–${pageEnd} 个片段，共 ${preview.chunk_count} 个`}
        </span>
        <div className="flex gap-1.5">
          <Button size="sm" variant="secondary" disabled={!canGoBack || loading} onClick={() => void onPage(Math.max(0, preview.offset - preview.limit))}>上一页</Button>
          <Button size="sm" variant="secondary" disabled={!canGoForward || loading} onClick={() => void onPage(preview.offset + preview.limit)}>下一页</Button>
        </div>
      </nav>

      <div className="divide-y divide-slate-200 rounded-lg border border-slate-200 bg-white">
        {blocks.map((block) => {
          const draft = drafts[block.chunk_id];
          const isEditing = editingId === block.chunk_id;
          const isLong = block.content.length > INLINE_CONTENT_CHARS;
          const showFull = expanded[block.chunk_id] || !isLong;
          const displayed = showFull ? block.content : block.snippet;
          return (
            <article id={`chunk-${block.chunk_id}`} tabIndex={-1} key={block.chunk_id} className={`min-w-0 scroll-mt-32 p-4 focus:outline-none ${block.chunk_id === targetChunkId || block.seq === focusSeq ? "bg-brand-50 ring-2 ring-inset ring-brand-300" : ""}`}>
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-600">
                <span className="min-w-0 font-medium text-slate-800">{block.heading_path || block.source_ref || `片段 ${block.seq}`}</span>
                <span>#{block.seq}</span>
                {block.page_from ? <span>第 {block.page_from}{block.page_to > block.page_from ? `-${block.page_to}` : ""} 页</span> : null}
                <span>{block.block_type}</span>
                {block.corrected ? <span className="rounded bg-emerald-50 px-1.5 py-0.5 font-medium text-emerald-700">已修正</span> : null}
                {draft ? <span className="rounded bg-amber-50 px-1.5 py-0.5 font-medium text-amber-700">待提交修正</span> : null}
              </div>
              {isEditing ? (
                <div className="mt-2 space-y-2">
                  <label htmlFor={`correction-${block.chunk_id}`} className="text-xs font-medium text-slate-700">修正后的内容</label>
                  <textarea
                    id={`correction-${block.chunk_id}`}
                    value={editingText}
                    onChange={(event) => setEditingText(event.target.value)}
                    rows={Math.min(16, Math.max(4, Math.ceil(editingText.length / 60)))}
                    className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm leading-6 text-slate-950 focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/10"
                  />
                  <div className="flex gap-1.5">
                    <Button size="sm" onClick={() => saveEdit(block)} disabled={!editingText.trim()}>保存修改</Button>
                    <Button size="sm" variant="secondary" onClick={() => setEditingId("")}>取消</Button>
                  </div>
                </div>
              ) : (
                <PreviewChunkContent text={draft ?? displayed} />
              )}
              <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
                {isLong && !isEditing && !draft ? (
                  <button type="button" className="font-medium text-brand-700 hover:underline" onClick={() => setExpanded((current) => ({ ...current, [block.chunk_id]: !showFull }))}>
                    {showFull ? "收起" : `展开全文（${block.content.length} 字）`}
                  </button>
                ) : null}
                {editingAllowed && !isEditing ? (
                  <button type="button" className="font-medium text-brand-700 hover:underline" onClick={() => beginEdit(block)}>
                    {draft ? "继续修改" : "修正此片段"}
                  </button>
                ) : null}
                {draft && !isEditing ? (
                  <button type="button" className="font-medium text-slate-600 hover:underline" onClick={() => discardDraft(block.chunk_id)}>放弃修改</button>
                ) : null}
              </div>
              <details className="mt-2 min-w-0 text-xs text-slate-600">
                <summary className="cursor-pointer">技术详情</summary>
                <p className="mt-1 font-mono">Chunk {block.chunk_id} · {block.parser_name} · {Math.round(block.parse_confidence * 100)}% · 字符 {block.char_start}–{block.char_end} · {block.token_count} token{block.source_ref ? ` · ${block.source_ref}` : ""}</p>
              </details>
            </article>
          );
        })}
      </div>

      {editingAllowed ? (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 pt-3 text-xs text-slate-600">
          <span>{draftCount ? `已修改 ${draftCount} 个片段，提交后会生成新版本并重新索引；已发布内容不会原地改变。` : "发现解析错误可以就地修正；修正会在新版本中生效。"}</span>
          <Button size="sm" disabled={draftCount === 0 || submitting} loading={submitting} onClick={() => setReasonOpen(true)}>提交修正并生成新版本</Button>
        </div>
      ) : null}
      {submitError ? <Alert variant="error">{submitError}</Alert> : null}
      <TextInputDialog
        open={reasonOpen}
        title="提交修正"
        description={`将把 ${draftCount} 个片段的修正写入新版本并重新索引。请说明修正依据（例如原文页码）。`}
        label="修正说明"
        placeholder="例如：原文第 3 页写明报销上限为 2000 元"
        maxLength={500}
        submitLabel="提交"
        busy={submitting}
        error={submitError}
        onClose={() => { if (!submitting) setReasonOpen(false); }}
        onSubmit={(reason) => void submitCorrections(reason)}
      />
    </div>
  );
}
