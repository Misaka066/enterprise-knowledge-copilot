"use client";

import React from "react";
import { HelpTip, type HelpTipTone } from "@/components/ui/help-tip";
import { Icon } from "@/components/ui/icon";

interface InputProps extends React.InputHTMLAttributes<HTMLInputElement> {
  label?: string;
  tooltip?: React.ReactNode;
  tooltipTone?: HelpTipTone;
  error?: string;
  helperText?: string;
  containerClassName?: string;
}

export const Input = React.forwardRef<HTMLInputElement, InputProps>(
  ({ className = "", containerClassName = "w-full", label, tooltip, tooltipTone, error, helperText, type = "text", id, ...props }, ref) => {
    const generatedId = React.useId();
    const controlId = id ?? generatedId;
    const messageId = `${controlId}-message`;
    const describedBy = error || helperText ? messageId : props["aria-describedby"];

    return (
      <div className={`flex min-w-0 flex-col gap-1.5 ${containerClassName}`}>
        {label && (
          <div className="flex min-w-0 items-center gap-1">
            <label htmlFor={controlId} className="min-w-0 text-xs font-medium text-slate-700">
              {label}
            </label>
            {tooltip ? <HelpTip label={label} content={tooltip} tone={tooltipTone} /> : null}
          </div>
        )}
        <input
          ref={ref}
          type={type}
          {...props}
          id={controlId}
          aria-invalid={error ? true : props["aria-invalid"]}
          aria-describedby={describedBy}
          className={`min-h-10 w-full min-w-0 rounded-lg border bg-white px-3 py-2 text-sm text-slate-950 transition-[border-color,box-shadow,background-color] duration-150 placeholder:text-slate-500 focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/15 focus-visible:outline-none disabled:cursor-not-allowed disabled:bg-slate-100 disabled:text-slate-500 ${
            error
              ? "border-red-300 focus:border-red-500 focus:ring-red-500/15"
              : "border-slate-300 hover:border-slate-400"
          } ${className}`}
        />
        {error ? (
          <p id={messageId} className="animate-fade-in text-xs font-medium text-red-700 [overflow-wrap:anywhere]">{error}</p>
        ) : helperText ? (
          <p id={messageId} className="text-xs leading-relaxed text-slate-600 [overflow-wrap:anywhere]">{helperText}</p>
        ) : null}
      </div>
    );
  }
);
Input.displayName = "Input";

interface TextareaProps extends React.TextareaHTMLAttributes<HTMLTextAreaElement> {
  label?: string;
  tooltip?: React.ReactNode;
  tooltipTone?: HelpTipTone;
  error?: string;
  helperText?: string;
  containerClassName?: string;
}

export const Textarea = React.forwardRef<HTMLTextAreaElement, TextareaProps>(
  ({ className = "", containerClassName = "w-full", label, tooltip, tooltipTone, error, helperText, id, ...props }, ref) => {
    const generatedId = React.useId();
    const controlId = id ?? generatedId;
    const messageId = `${controlId}-message`;
    const describedBy = error || helperText ? messageId : props["aria-describedby"];

    return (
      <div className={`flex min-w-0 flex-col gap-1.5 ${containerClassName}`}>
        {label && (
          <div className="flex min-w-0 items-center gap-1">
            <label htmlFor={controlId} className="min-w-0 text-xs font-medium text-slate-700">
              {label}
            </label>
            {tooltip ? <HelpTip label={label} content={tooltip} tone={tooltipTone} /> : null}
          </div>
        )}
        <textarea
          ref={ref}
          {...props}
          id={controlId}
          aria-invalid={error ? true : props["aria-invalid"]}
          aria-describedby={describedBy}
          className={`min-h-[96px] w-full min-w-0 resize-y rounded-lg border bg-white px-3 py-2 text-sm text-slate-950 transition-[border-color,box-shadow,background-color] duration-150 placeholder:text-slate-500 focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/15 focus-visible:outline-none disabled:cursor-not-allowed disabled:bg-slate-100 disabled:text-slate-500 ${
            error
              ? "border-red-300 focus:border-red-500 focus:ring-red-500/15"
              : "border-slate-300 hover:border-slate-400"
          } ${className}`}
        />
        {error ? (
          <p id={messageId} className="animate-fade-in text-xs font-medium text-red-700 [overflow-wrap:anywhere]">{error}</p>
        ) : helperText ? (
          <p id={messageId} className="text-xs leading-relaxed text-slate-600 [overflow-wrap:anywhere]">{helperText}</p>
        ) : null}
      </div>
    );
  }
);
Textarea.displayName = "Textarea";

interface SelectProps extends React.SelectHTMLAttributes<HTMLSelectElement> {
  label?: string;
  tooltip?: React.ReactNode;
  tooltipTone?: HelpTipTone;
  error?: string;
  helperText?: string;
  containerClassName?: string;
}

const HAS_WIDTH_RE = /(?:^|\s)(?:[a-z0-9-]+:)?w-/;

export const Select = React.forwardRef<HTMLSelectElement, SelectProps>(
  ({ className = "", containerClassName = "w-full", label, tooltip, tooltipTone, error, helperText, children, id, ...props }, ref) => {
    const generatedId = React.useId();
    const controlId = id ?? generatedId;
    const messageId = `${controlId}-message`;
    const describedBy = error || helperText ? messageId : props["aria-describedby"];
    const widthClass = HAS_WIDTH_RE.test(className) ? "" : "w-full";

    return (
      <div className={`flex min-w-0 max-w-full flex-col gap-1.5 ${containerClassName}`}>
        {label && (
          <div className="flex min-w-0 items-center gap-1">
            <label htmlFor={controlId} className="min-w-0 text-xs font-medium text-slate-700">
              {label}
            </label>
            {tooltip ? <HelpTip label={label} content={tooltip} tone={tooltipTone} /> : null}
          </div>
        )}
        <div className={`relative min-w-0 max-w-full ${widthClass || "inline-block self-start"}`}>
          <select
            ref={ref}
            {...props}
            id={controlId}
            aria-invalid={error ? true : props["aria-invalid"]}
            aria-describedby={describedBy}
            className={`app-select h-10 ${widthClass} min-w-0 max-w-full appearance-none truncate rounded-lg border bg-white py-2 pl-3 pr-9 text-sm text-slate-950 transition-[border-color,box-shadow,background-color] duration-150 focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/15 focus-visible:outline-none disabled:cursor-not-allowed disabled:bg-slate-100 disabled:text-slate-500 ${
              error
                ? "border-red-300 focus:border-red-500 focus:ring-red-500/15"
                : "border-slate-300 hover:border-slate-400"
            } ${className}`.trim()}
          >
            {children}
          </select>
          <Icon
            name="chevron-down"
            size="sm"
            className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-slate-400"
          />
        </div>
        {error ? (
          <p id={messageId} className="animate-fade-in text-xs font-medium text-red-700 [overflow-wrap:anywhere]">{error}</p>
        ) : helperText ? (
          <p id={messageId} className="text-xs leading-relaxed text-slate-600 [overflow-wrap:anywhere]">{helperText}</p>
        ) : null}
      </div>
    );
  }
);
Select.displayName = "Select";
