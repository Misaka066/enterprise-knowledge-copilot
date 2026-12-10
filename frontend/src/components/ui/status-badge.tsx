"use client";

import React from "react";

type BadgeVariant = "success" | "warning" | "error" | "info" | "neutral" | "brand";

interface StatusBadgeProps extends React.HTMLAttributes<HTMLSpanElement> {
  status?: string;
  variant?: BadgeVariant;
  dot?: boolean;
}

export function StatusBadge({ status, variant, dot = true, className = "", children, ...props }: StatusBadgeProps) {
  const getVariant = (): BadgeVariant => {
    if (variant) return variant;
    if (!status) return "neutral";
    const s = status.toLowerCase();
    if (["completed", "success", "ok", "active", "indexed", "owner", "true"].includes(s)) return "success";
    if (["failed", "error", "critical", "false", "denied", "rejected"].includes(s)) return "error";
    if (["running", "processing", "info", "read", "write"].includes(s)) {
      if (s === "read" || s === "write") return "brand";
      return "info";
    }
    if (["warning", "pending", "pending_approval"].includes(s)) return "warning";
    return "neutral";
  };

  const currentVariant = getVariant();
  const label = children || status;

  const styles = {
    success: "bg-emerald-50 text-emerald-700 border-emerald-200/60",
    error: "bg-red-50 text-red-700 border-red-200/60",
    info: "bg-sky-50 text-sky-700 border-sky-200/60",
    warning: "bg-amber-50 text-amber-700 border-amber-200/60",
    brand: "bg-brand-50 text-brand-700 border-brand-200/60",
    neutral: "bg-slate-50 text-slate-600 border-slate-200/80",
  };

  const dots = {
    success: "bg-emerald-500",
    error: "bg-red-500",
    info: "bg-sky-500",
    warning: "bg-amber-500",
    brand: "bg-brand-500",
    neutral: "bg-slate-400",
  };

  return (
    <span
      className={`inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border px-2.5 py-0.5 text-xs font-medium transition-colors duration-200 ${styles[currentVariant]} ${className}`}
      {...props}
    >
      {dot ? <span aria-hidden="true" className={`h-1.5 w-1.5 rounded-full ${dots[currentVariant]}`} /> : null}
      <span>{label}</span>
    </span>
  );
}
