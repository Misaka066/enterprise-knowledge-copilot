"use client";

import { FormEvent, useEffect, useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ModalDialog } from "@/components/ui/modal-dialog";

type TextInputDialogProps = {
  open: boolean;
  title: string;
  description?: React.ReactNode;
  label: string;
  initialValue?: string;
  placeholder?: string;
  maxLength?: number;
  submitLabel: string;
  busy?: boolean;
  error?: string;
  onSubmit: (value: string) => void;
  onClose: () => void;
};

export function TextInputDialog({
  open,
  title,
  description,
  label,
  initialValue = "",
  placeholder,
  maxLength,
  submitLabel,
  busy = false,
  error = "",
  onSubmit,
  onClose,
}: TextInputDialogProps) {
  const titleId = useId();
  const [value, setValue] = useState(initialValue);

  useEffect(() => {
    if (open) setValue(initialValue);
  }, [initialValue, open]);

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const nextValue = value.trim();
    if (!nextValue || busy) return;
    onSubmit(nextValue);
  }

  return (
    <ModalDialog open={open} busy={busy} labelledBy={titleId} onClose={onClose}>
      <form onSubmit={handleSubmit} className="p-5 sm:p-6">
        <h2 id={titleId} className="text-lg font-semibold text-slate-950 [overflow-wrap:anywhere]">
          {title}
        </h2>
        {description ? <div className="mt-2 text-sm leading-relaxed text-slate-600 [overflow-wrap:anywhere]">{description}</div> : null}
        <Input
          containerClassName="mt-4 w-full"
          label={label}
          value={value}
          placeholder={placeholder}
          maxLength={maxLength}
          autoFocus
          autoComplete="off"
          disabled={busy}
          onChange={(event) => setValue(event.target.value)}
          error={error}
        />
        <div className="mt-6 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <Button type="button" variant="secondary" disabled={busy} onClick={onClose}>
            取消
          </Button>
          <Button type="submit" loading={busy} disabled={!value.trim()}>
            {submitLabel}
          </Button>
        </div>
      </form>
    </ModalDialog>
  );
}
