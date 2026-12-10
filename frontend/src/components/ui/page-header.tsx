"use client";

import React from "react";
import Link from "next/link";

interface Breadcrumb {
  href: string;
  label: string;
}

interface PageHeaderProps extends React.HTMLAttributes<HTMLDivElement> {
  title: string;
  description?: string;
  actions?: React.ReactNode;
  breadcrumbs?: Breadcrumb[];
}

export function PageHeader({
  title,
  description,
  actions,
  breadcrumbs,
  className = "",
  ...props
}: PageHeaderProps) {
  return (
    <div
      className={`flex flex-col gap-4 border-b border-slate-200 pb-5 sm:flex-row sm:items-start sm:justify-between ${className}`}
      {...props}
    >
      <div className="flex-1 min-w-0">
        {breadcrumbs && breadcrumbs.length > 0 && (
          <nav aria-label="面包屑" className="mb-2.5 flex items-center gap-1.5 text-xs font-medium text-slate-500">
            {breadcrumbs.map((crumb, idx) => (
              <React.Fragment key={crumb.href}>
                {idx > 0 && <span className="text-slate-300">/</span>}
                <Link href={crumb.href} className="transition-colors hover:text-slate-950">
                  {crumb.label}
                </Link>
              </React.Fragment>
            ))}
          </nav>
        )}
        <h1 className="text-[22px] font-semibold leading-7 text-slate-950">
          {title}
        </h1>
        {description && (
          <p className="mt-2 max-w-3xl text-sm leading-relaxed text-slate-600">
            {description}
          </p>
        )}
      </div>
      {actions && (
        <div className="flex flex-wrap items-center gap-2 sm:pt-0.5">
          {actions}
        </div>
      )}
    </div>
  );
}
