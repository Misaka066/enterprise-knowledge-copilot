"use client";

import { useEffect, useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ModalDialog } from "@/components/ui/modal-dialog";

export function ConfirmDialog({
  open,
  title,
  description,
  confirmLabel,
  requiredText,
  confirmationLabel = "输入名称以确认",
  busy = false,
  confirmDisabled = false,
  error = "",
  onConfirm,
  onClose,
}: {
  open: boolean;
  title: string;
  description: React.ReactNode;
  confirmLabel: string;
  requiredText?: string;
  confirmationLabel?: string;
  busy?: boolean;
  confirmDisabled?: boolean;
  error?: string;
  onConfirm: () => void;
  onClose: () => void;
}) {
  const titleId = useId();
  const [confirmation, setConfirmation] = useState("");

  useEffect(() => {
    if (open) setConfirmation("");
  }, [open, requiredText]);

  const confirmationMatches = !requiredText || confirmation === requiredText;

  return (
    <ModalDialog open={open} busy={busy} labelledBy={titleId} onClose={onClose}>
      <div className="p-5 sm:p-6">
        <h2 id={titleId} className="text-lg font-semibold text-slate-950 [overflow-wrap:anywhere]">
          {title}
        </h2>
        <div className="mt-2 text-sm leading-relaxed text-slate-600 [overflow-wrap:anywhere]">{description}</div>
        {requiredText ? (
          <Input
            containerClassName="mt-4 w-full"
            label={confirmationLabel}
            value={confirmation}
            autoComplete="off"
            spellCheck={false}
            onChange={(event) => setConfirmation(event.target.value)}
            helperText={`请输入：${requiredText}`}
          />
        ) : null}
        {error ? (
          <p role="alert" className="mt-3 text-xs font-medium text-red-700 [overflow-wrap:anywhere]">
            {error}
          </p>
        ) : null}
        <div className="mt-6 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <Button type="button" variant="secondary" disabled={busy} onClick={onClose}>
            取消
          </Button>
          <Button type="button" variant="danger" loading={busy} disabled={confirmDisabled || !confirmationMatches} onClick={onConfirm}>
            {confirmLabel}
          </Button>
        </div>
      </div>
    </ModalDialog>
  );
}
