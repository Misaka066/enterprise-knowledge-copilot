"use client";

import React from "react";
import { Icon } from "@/components/ui/icon";

type DisclosureVariant = "card" | "subtle" | "inline";

interface DisclosureProps extends Omit<React.DetailsHTMLAttributes<HTMLDetailsElement>, "title"> {
  title: React.ReactNode;
  meta?: React.ReactNode;
  variant?: DisclosureVariant;
  summaryClassName?: string;
  bodyClassName?: string;
}

/**
 * Unified native <details> disclosure primitive (Modern Web Guidance accordion pattern):
 * hides inconsistent browser markers, keeps Cmd+F find-in-page auto-reveal intact,
 * and rotates a single chevron indicator cleanly.
 */
export function Disclosure({
  title,
  meta,
  variant = "card",
  className = "",
  summaryClassName = "",
  bodyClassName = "",
  children,
  ...props
}: DisclosureProps) {
  const containerStyles: Record<DisclosureVariant, string> = {
    card: "group app-disclosure min-w-0 rounded-lg border border-slate-200 bg-white",
    subtle: "group app-disclosure min-w-0 rounded-lg border border-slate-200/80 bg-slate-50/70",
    inline: "group app-disclosure min-w-0",
  };

  const triggerStyles: Record<DisclosureVariant, string> = {
    card: "flex cursor-pointer list-none items-center justify-between gap-3 rounded-lg px-5 py-3.5 text-sm font-semibold text-slate-950 transition-colors hover:bg-slate-50/80 group-open:rounded-b-none [&::-webkit-details-marker]:hidden",
    subtle: "flex cursor-pointer list-none items-center justify-between gap-2 rounded-lg px-3.5 py-2.5 text-xs font-medium text-slate-800 transition-colors hover:bg-slate-100/70 group-open:rounded-b-none [&::-webkit-details-marker]:hidden",
    inline: "inline-flex cursor-pointer list-none items-center gap-1 text-xs font-medium text-slate-600 transition-colors hover:text-slate-950 [&::-webkit-details-marker]:hidden",
  };

  const contentStyles: Record<DisclosureVariant, string> = {
    card: "min-w-0 border-t border-slate-200 px-5 pb-5 pt-4",
    subtle: "min-w-0 border-t border-slate-200/80 px-3.5 pb-3.5 pt-3",
    inline: "mt-2 min-w-0",
  };

  return (
    <details className={`${containerStyles[variant]} ${className}`.trim()} {...props}>
      <summary className={`${triggerStyles[variant]} ${summaryClassName}`.trim()}>
        <span className="flex min-w-0 items-center gap-2">
          {variant === "inline" ? (
            <Icon name="chevron-right" size="xs" className="text-slate-400 transition-transform duration-150 group-open:rotate-90" />
          ) : null}
          <span className="truncate">{title}</span>
          {meta ? <span className="shrink-0 text-xs font-normal text-slate-500">{meta}</span> : null}
        </span>
        {variant !== "inline" ? (
          <Icon
            name="chevron-down"
            size="sm"
            className="shrink-0 text-slate-400 transition-transform duration-150 group-open:rotate-180"
          />
        ) : null}
      </summary>
      <div className={`${contentStyles[variant]} ${bodyClassName}`.trim()}>{children}</div>
    </details>
  );
}
