"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Select, Textarea } from "@/components/ui/input";
import type { Document, EvidenceAnchor } from "@/lib/api/types";

type Props = {
  documents: Document[];
  anchors: EvidenceAnchor[];
  onChange: (anchors: EvidenceAnchor[]) => void;
  disabled?: boolean;
};

/**
 * W-05: gold evidence as "this document contains this text". The anchor is
 * matched against the served version at run time, so re-indexing does not
 * break it; a quote the new version no longer contains shows up as
 * unscorable instead of a silent miss.
 */
export function AnchorEditor({ documents, anchors, onChange, disabled }: Props) {
  const [documentId, setDocumentId] = useState("");
  const [quote, setQuote] = useState("");
  const names = new Map(documents.map((document) => [document.id, document.filename]));

  function add() {
    const text = quote.trim();
    if (!documentId || !text) return;
    if (anchors.some((anchor) => anchor.document_id === documentId && anchor.quote === text)) return;
    onChange([...anchors, { document_id: documentId, quote: text }]);
    setQuote("");
  }

  return (
    <fieldset className="space-y-3" disabled={disabled}>
      <legend className="text-xs font-medium text-slate-700">证据锚点（文档 + 原文摘录）</legend>
      {anchors.length > 0 ? (
        <ul aria-label="已添加的证据锚点" className="divide-y divide-slate-200 border-y border-slate-200 text-sm">
          {anchors.map((anchor, index) => (
            <li key={`${anchor.document_id}:${anchor.quote}`} className="flex items-start justify-between gap-3 py-2">
              <div className="min-w-0">
                <p className="text-xs text-slate-600">{names.get(anchor.document_id) ?? "（文档不在列表中）"}</p>
                <p className="mt-0.5 line-clamp-2 text-slate-950">{anchor.quote}</p>
              </div>
              <Button type="button" size="sm" variant="secondary" onClick={() => onChange(anchors.filter((_, position) => position !== index))}>移除</Button>
            </li>
          ))}
        </ul>
      ) : <p className="text-xs text-slate-600">还没有锚点。没有锚点的问题不计入召回指标。</p>}
      <Select label="证据文档" value={documentId} onChange={(event) => setDocumentId(event.target.value)}>
        <option value="">选择文档</option>
        {documents.map((document) => <option key={document.id} value={document.id}>{document.filename}</option>)}
      </Select>
      <Textarea label="原文摘录" value={quote} onChange={(event) => setQuote(event.target.value)} rows={3} placeholder="从文档里原样复制一句能证明答案的话" helperText="按原文匹配，忽略空白和全半角差异；太短的摘录会匹配到过多片段，评测时记为无法计分。" />
      <Button type="button" size="sm" variant="secondary" disabled={!documentId || !quote.trim()} onClick={add}>添加锚点</Button>
    </fieldset>
  );
}
