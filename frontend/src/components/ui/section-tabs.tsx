"use client";

import { useEffect, useRef } from "react";

type SectionTab = { id: string; label: string; count?: number };

export function SectionTabs({ items, value, onChange, label }: {
  items: readonly SectionTab[];
  value: string;
  onChange: (value: string) => void;
  label: string;
}) {
  const activeRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    const activeEl = activeRef.current;
    if (!activeEl || typeof activeEl.scrollIntoView !== "function") return;
    activeEl.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [value]);

  return (
    <nav
      aria-label={label}
      className="app-tabs-scroller flex flex-nowrap gap-x-5 overflow-x-auto border-b border-slate-200 whitespace-nowrap"
    >
      {items.map((item) => {
        const active = value === item.id;
        return (
          <button
            key={item.id}
            ref={active ? activeRef : undefined}
            type="button"
            aria-current={active ? "page" : undefined}
            onClick={() => onChange(item.id)}
            className={`relative inline-flex min-h-11 shrink-0 items-center gap-2 border-b-2 px-1 text-sm font-medium transition-colors focus-visible:-outline-offset-2 ${
              active
                ? "border-brand-600 text-brand-700"
                : "border-transparent text-slate-600 hover:border-slate-300 hover:text-slate-950"
            }`}
          >
            {item.label}
            {item.count != null && (
              <span className="rounded bg-slate-100 px-1.5 py-0.5 text-xs tabular-nums text-slate-600">
                {item.count}
              </span>
            )}
          </button>
        );
      })}
    </nav>
  );
}
