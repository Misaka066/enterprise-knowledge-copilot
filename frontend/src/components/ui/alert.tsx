"use client";

import React, { useState } from "react";
import { Icon, type IconName } from "@/components/ui/icon";

type AlertVariant = "success" | "warning" | "error" | "info";

interface AlertProps {
  variant?: AlertVariant;
  title?: string;
  children: React.ReactNode;
  dismissible?: boolean;
  className?: string;
}

export function Alert({
  variant = "info",
  title,
  children,
  dismissible = false,
  className = "",
}: AlertProps) {
  const [visible, setVisible] = useState(true);

  if (!visible) return null;

  const styles = {
    success: "bg-emerald-50/80 text-emerald-900 border-emerald-200/80",
    error: "bg-red-50/90 text-red-900 border-red-200/80",
    warning: "bg-amber-50/90 text-amber-950 border-amber-200/80",
    info: "bg-brand-50/80 text-brand-900 border-brand-200/80",
  };

  const icons: Record<AlertVariant, IconName> = {
    success: "check-circle",
    error: "alert-circle",
    warning: "alert",
    info: "info",
  };

  const iconTone: Record<AlertVariant, string> = {
    success: "text-emerald-600",
    error: "text-red-600",
    warning: "text-amber-600",
    info: "text-brand-600",
  };

  const role = variant === "error" || variant === "warning" ? "alert" : "status";

  return (
    <div
      className={`flex items-start gap-2.5 rounded-lg border px-3.5 py-3 text-sm leading-relaxed transition-colors duration-150 animate-fade-in ${styles[variant]} ${className}`}
      role={role}
    >
      <Icon name={icons[variant]} size="sm" className={`mt-0.5 shrink-0 ${iconTone[variant]}`} />
      <div className="min-w-0 flex-1">
        {title && <h5 className="mb-1 text-sm font-semibold">{title}</h5>}
        <div>{children}</div>
      </div>
      {dismissible && (
        <button
          type="button"
          onClick={() => setVisible(false)}
          className="min-h-7 shrink-0 rounded px-2 text-xs font-medium text-current opacity-70 transition-opacity hover:opacity-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-current"
          aria-label="关闭提示"
        >
          关闭
        </button>
      )}
    </div>
  );
}
