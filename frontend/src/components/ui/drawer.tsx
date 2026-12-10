"use client";

import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { IconButton } from "@/components/ui/icon";

function focusable(container: HTMLElement | null) {
  return Array.from(
    container?.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ) ?? [],
  ).filter((element) => !element.hasAttribute("hidden"));
}

function hasOpenModalDialog(): boolean {
  try {
    return Boolean(document.querySelector("dialog:modal") ?? document.querySelector("dialog[open]"));
  } catch {
    return Boolean(document.querySelector("dialog[open]"));
  }
}

const HAS_MAX_WIDTH_RE = /(?:^|\s)(?:[a-z0-9-]+:)?max-w-/;

export function Drawer({
  open,
  title,
  onClose,
  children,
  side = "right",
  widthClassName = "max-w-[24rem]",
  className = "",
}: {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
  side?: "left" | "right";
  widthClassName?: string;
  className?: string;
}) {
  const [mounted, setMounted] = useState(false);
  const panelRef = useRef<HTMLElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const titleId = useId();

  useEffect(() => setMounted(true), []);
  useEffect(() => {
    if (!open || !mounted) return;
    openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const originalOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    // The portal must exist before focusing. A deferred restore from a
    // StrictMode cleanup can otherwise steal focus from the next setup.
    closeRef.current?.focus();
    return () => {
      document.body.style.overflow = originalOverflow;
      if (openerRef.current?.isConnected) openerRef.current.focus();
    };
  }, [mounted, open]);

  useEffect(() => {
    if (!open || !mounted) return;
    const onKeyDown = (event: KeyboardEvent) => {
      // Yield to any foreground native <dialog> or higher-layer popover/menu that already handled the key.
      if (event.defaultPrevented || hasOpenModalDialog()) return;
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key !== "Tab") return;
      const items = focusable(panelRef.current);
      if (!items.length) {
        event.preventDefault();
        return;
      }
      const activeIndex = items.indexOf(document.activeElement as HTMLElement);
      const nextIndex = event.shiftKey
        ? activeIndex <= 0 ? items.length - 1 : activeIndex - 1
        : activeIndex === items.length - 1 ? 0 : activeIndex + 1;
      event.preventDefault();
      items[nextIndex]?.focus();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [mounted, onClose, open]);

  if (!mounted || !open) return null;
  return createPortal(
    <div className="fixed inset-0 z-[60]">
      <button
        type="button"
        aria-label={`关闭${title}`}
        tabIndex={-1}
        className="absolute inset-0 bg-slate-950/25"
        onClick={onClose}
      />
      <aside
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className={`absolute inset-y-0 flex w-full ${HAS_MAX_WIDTH_RE.test(className) ? "" : widthClassName} flex-col border-slate-200 bg-white shadow-xl ${
          side === "left" ? "left-0 border-r" : "right-0 border-l"
        } ${className}`.trim()}
      >
        <header className="flex min-h-14 items-center justify-between gap-2 border-b border-slate-200 px-4 pt-[env(safe-area-inset-top)]">
          <h2 id={titleId} className="min-w-0 truncate text-base font-semibold text-slate-950">{title}</h2>
          <IconButton ref={closeRef} label="关闭" icon="close" onClick={onClose} />
        </header>
        <div className="min-h-0 flex-1 overflow-y-auto pb-[env(safe-area-inset-bottom)]">{children}</div>
      </aside>
    </div>,
    document.body,
  );
}
