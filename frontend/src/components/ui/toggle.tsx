"use client";

import React from "react";

interface SwitchProps extends Omit<React.InputHTMLAttributes<HTMLInputElement>, "type" | "size"> {
  label?: string;
}

/**
 * Accessible binary switch backed by a native checkbox with role="switch"
 * so form semantics, keyboard toggling (Space), and labels work natively.
 */
export const Switch = React.forwardRef<HTMLInputElement, SwitchProps>(
  ({ className = "", disabled, id, label, ...props }, ref) => {
    const generatedId = React.useId();
    const controlId = id ?? generatedId;
    return (
      <span className={`relative inline-flex h-5 w-9 shrink-0 items-center ${className}`.trim()}>
        <input
          ref={ref}
          id={controlId}
          type="checkbox"
          role="switch"
          aria-label={props["aria-label"] ?? label}
          disabled={disabled}
          className="peer absolute inset-0 z-10 m-0 h-full w-full cursor-pointer opacity-0 disabled:cursor-not-allowed"
          {...props}
        />
        <span
          aria-hidden="true"
          className="pointer-events-none block h-5 w-9 rounded-full bg-slate-300 transition-colors duration-150 peer-checked:bg-brand-600 peer-focus-visible:outline peer-focus-visible:outline-2 peer-focus-visible:outline-offset-2 peer-focus-visible:outline-brand-600 peer-disabled:opacity-50"
        />
        <span
          aria-hidden="true"
          className="pointer-events-none absolute left-0.5 top-0.5 h-4 w-4 rounded-full bg-white shadow-sm transition-transform duration-150 peer-checked:translate-x-4"
        />
      </span>
    );
  },
);
Switch.displayName = "Switch";

interface CheckboxProps extends Omit<React.InputHTMLAttributes<HTMLInputElement>, "type"> {
  /** Optional explicit className appended to the checkbox control. */
  className?: string;
}

/**
 * Brand-consistent custom checkbox using appearance:none + CSS SVG mask
 * (Modern Web Guidance checkbox pattern) — works without @tailwindcss/forms.
 */
export const Checkbox = React.forwardRef<HTMLInputElement, CheckboxProps>(
  ({ className = "", ...props }, ref) => (
    <input
      ref={ref}
      type="checkbox"
      className={`app-checkbox shrink-0 ${className}`.trim()}
      {...props}
    />
  ),
);
Checkbox.displayName = "Checkbox";
