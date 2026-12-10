"use client";

import { type FormEvent, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/input";
import { ModalDialog } from "@/components/ui/modal-dialog";
import type { Document, DocumentApplicabilityUpdate } from "@/lib/api/types";

/**
 * Only the fields that differ from the document are sent, so an unchanged
 * bound is never rewritten and an emptied one is cleared with null.
 */
export function applicabilityChanges(
  document: Document,
  draft: { effectiveFrom: string; effectiveUntil: string; supersedesId: string; note: string },
): DocumentApplicabilityUpdate {
  const changes: DocumentApplicabilityUpdate = {};
  const from = draft.effectiveFrom || null;
  const until = draft.effectiveUntil || null;
  const supersedes = draft.supersedesId || null;
  const note = draft.note.trim();
  if (from !== (document.effective_from ?? null)) changes.effective_from = from;
  if (until !== (document.effective_until ?? null)) changes.effective_until = until;
  if (supersedes !== (document.supersedes_document_id ?? null)) changes.supersedes_document_id = supersedes;
  if (note !== (document.applicability_note ?? "")) changes.applicability_note = note;
  return changes;
}

/**
 * I-07: the owner states when a document's rule applies and which document it
 * replaces. Upload order never implies either; a replacement only takes over
 * once it has taken effect, and the old rule stays retired afterwards.
 */
export function ApplicabilityDialog({
  document,
  candidates,
  busy,
  onClose,
  onConfirm,
}: {
  document: Document | null;
  /** Other documents in the same knowledge base. */
  candidates: Document[];
  busy: boolean;
  onClose: () => void;
  onConfirm: (changes: DocumentApplicabilityUpdate) => Promise<void>;
}) {
  const [effectiveFrom, setEffectiveFrom] = useState("");
  const [effectiveUntil, setEffectiveUntil] = useState("");
  const [supersedesId, setSupersedesId] = useState("");
  const [note, setNote] = useState("");
  const [dialogError, setDialogError] = useState("");

  useEffect(() => {
    setEffectiveFrom(document?.effective_from ?? "");
    setEffectiveUntil(document?.effective_until ?? "");
    setSupersedesId(document?.supersedes_document_id ?? "");
    setNote(document?.applicability_note ?? "");
    setDialogError("");
  }, [document]);

  if (!document) return <ModalDialog open={false} onClose={onClose}>{null}</ModalDialog>;
  const changes = applicabilityChanges(document, { effectiveFrom, effectiveUntil, supersedesId, note });
  const inverted = Boolean(effectiveFrom && effectiveUntil && effectiveFrom > effectiveUntil);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setDialogError("");
    if (inverted) return;
    try {
      await onConfirm(changes);
    } catch (error) {
      setDialogError(error instanceof Error ? error.message : "适用期保存失败");
    }
  }

  return (
    <ModalDialog
      open={Boolean(document)}
      busy={busy}
      labelledBy="applicability-title"
      maxWidthClass="w-[min(92vw,32rem)]"
      onClose={onClose}
    >
      <form onSubmit={submit} className="space-y-4 p-5 sm:p-6">
        <div>
          <h2 id="applicability-title" className="text-lg font-semibold text-slate-950">适用期与替代关系</h2>
          <p className="mt-1 truncate text-sm text-slate-600">{document.filename}</p>
          <p className="mt-2 text-xs leading-5 text-slate-500">按北京时间整天计算，留空表示不限；超期或被新文档替代后不再用于回答。</p>
        </div>
        <div className="grid gap-3 sm:grid-cols-2">
          <Input label="生效日期" type="date" value={effectiveFrom} onChange={(event) => setEffectiveFrom(event.target.value)} />
          <Input label="失效日期" type="date" value={effectiveUntil} onChange={(event) => setEffectiveUntil(event.target.value)} />
        </div>
        {inverted ? <p role="alert" className="text-xs text-red-700">生效日期不能晚于失效日期。</p> : null}
        <Select
          label="替代的旧文档"
          value={supersedesId}
          onChange={(event) => setSupersedesId(event.target.value)}
          helperText="本文档生效后，所选旧文档将停止参与回答。"
        >
          <option value="">不替代其他文档</option>
          {candidates.filter((item) => item.id !== document.id).map((item) => <option key={item.id} value={item.id}>{item.filename}</option>)}
          {supersedesId && !candidates.some((item) => item.id === supersedesId) ? <option value={supersedesId}>当前关联的文档（不在列表中）</option> : null}
        </Select>
        <Input label="说明（可选）" value={note} maxLength={200} onChange={(event) => setNote(event.target.value)} placeholder="例如：2026 年版报销制度" />
        {dialogError ? <p role="alert" className="text-sm text-red-700">{dialogError}</p> : null}
        <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <Button type="button" variant="secondary" disabled={busy} onClick={onClose}>取消</Button>
          <Button type="submit" loading={busy} disabled={inverted || Object.keys(changes).length === 0}>保存</Button>
        </div>
      </form>
    </ModalDialog>
  );
}
