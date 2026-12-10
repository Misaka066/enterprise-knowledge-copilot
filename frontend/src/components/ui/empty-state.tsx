"use client";

import React from "react";
import { Icon, type IconName } from "@/components/ui/icon";

interface EmptyStateProps {
  title: string;
  description?: string;
  iconType?: "folder" | "search" | "users" | "settings" | "database" | "chat" | "alert";
  action?: React.ReactNode;
  className?: string;
}

const iconNames: Record<NonNullable<EmptyStateProps["iconType"]>, IconName> = {
  folder: "folder",
  search: "search",
  users: "users",
  settings: "settings",
  database: "database",
  chat: "new-message",
  alert: "alert",
};

export function EmptyState({
  title,
  description,
  iconType = "database",
  action,
  className = "",
}: EmptyStateProps) {
  return (
    <div
      className={`flex flex-col items-center justify-center rounded-lg border border-slate-200/80 bg-white px-6 py-10 text-center animate-fade-in md:py-12 ${className}`}
    >
      <Icon name={iconNames[iconType]} size="lg" className="mb-3 text-slate-400" />
      <h3 className="text-sm font-semibold leading-snug text-slate-900">{title}</h3>
      {description ? <p className="mt-1.5 max-w-sm text-xs leading-relaxed text-slate-500">{description}</p> : null}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}
