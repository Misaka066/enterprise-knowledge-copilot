"use client";

import { type ReactNode, useEffect, useRef } from "react";
import { IconButton } from "@/components/ui/icon";

export type ModalDialogProps = {
  open: boolean;
  busy?: boolean;
  ariaLabel?: string;
  labelledBy?: string;
  title?: string;
  maxWidthClass?: string;
  className?: string;
  onClose: () => void;
  children: ReactNode;
};

/**
 * Unified native <dialog> primitive:
 * - Always opens via showModal() so browser top-layer, inert background, and focus trapping work reliably.
 * - Uses native `closedby="any"` (or `"none"` while busy) with a pointerdown/pointerup light-dismiss fallback for
 *   browsers that do not yet support `closedby` (e.g. Safari) without accidentally dismissing text-selection drags.
 * - Pairs with `dialog:modal` / `dialog::backdrop` overscroll containment rules in globals.css.
 */
export function ModalDialog({
  open,
  busy = false,
  ariaLabel,
  labelledBy,
  title,
  maxWidthClass = "w-[min(92vw,30rem)]",
  className = "",
  onClose,
  children,
}: ModalDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open && !dialog.open) {
      if (typeof dialog.showModal === "function") dialog.showModal();
      else dialog.setAttribute("open", "");
    } else if (!open && dialog.open) {
      dialog.close();
    }
  }, [open]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog || !open) return;
    if (typeof HTMLDialogElement !== "undefined" && "closedBy" in HTMLDialogElement.prototype) return;

    const isOutside = (event: PointerEvent) => {
      const rect = dialog.getBoundingClientRect();
      return (
        event.clientX < rect.left
        || event.clientX > rect.right
        || event.clientY < rect.top
        || event.clientY > rect.bottom
      );
    };
    let pressedOutside = false;
    const onPointerDown = (event: PointerEvent) => {
      pressedOutside = isOutside(event);
    };
    const onPointerUp = (event: PointerEvent) => {
      if (!busy && pressedOutside && isOutside(event)) onClose();
      pressedOutside = false;
    };
    dialog.addEventListener("pointerdown", onPointerDown);
    dialog.addEventListener("pointerup", onPointerUp);
    return () => {
      dialog.removeEventListener("pointerdown", onPointerDown);
      dialog.removeEventListener("pointerup", onPointerUp);
    };
  }, [busy, onClose, open]);

  return (
    <dialog
      ref={dialogRef}
      aria-label={ariaLabel}
      aria-labelledby={labelledBy}
      {...({ closedby: busy ? "none" : "any" } as Record<string, string>)}
      onCancel={(event) => {
        if (busy) event.preventDefault();
        else onClose();
      }}
      onClose={() => {
        if (open && !busy) onClose();
      }}
      className={`${maxWidthClass} rounded-lg border border-slate-200 bg-white p-0 text-slate-950 shadow-xl backdrop:bg-slate-950/35 backdrop:backdrop-blur-[1px] ${className}`}
    >
      {title ? (
        <>
          <div className="flex items-center justify-between border-b border-slate-200 px-5 py-4">
            <h2 id={labelledBy} className="text-base font-semibold text-slate-950">{title}</h2>
            <IconButton label="关闭对话框" icon="close" disabled={busy} onClick={onClose} />
          </div>
          <div className="p-5">{children}</div>
        </>
      ) : (
        children
      )}
    </dialog>
  );
}
