"use client";

import React from "react";
import Link from "next/link";

interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: "primary" | "secondary" | "danger" | "danger-ghost" | "ghost";
  size?: "xs" | "sm" | "md" | "lg";
  loading?: boolean;
}

export function buttonClassName({
  variant = "primary",
  size = "md",
  className = "",
}: Pick<ButtonProps, "variant" | "size" | "className"> = {}) {
  const baseStyle =
    "inline-flex shrink-0 items-center justify-center whitespace-nowrap rounded-lg font-medium transition-[background-color,border-color,color,box-shadow,transform] duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500 focus-visible:ring-offset-2 active:translate-y-px disabled:pointer-events-none disabled:opacity-50";

  const variants = {
    primary: "bg-brand-600 text-white hover:bg-brand-700",
    secondary: "border border-slate-300 bg-white text-slate-700 hover:border-slate-400 hover:bg-slate-50 hover:text-slate-950",
    danger: "bg-red-600 text-white hover:bg-red-700",
    "danger-ghost": "text-slate-600 hover:bg-red-50 hover:text-red-700",
    ghost: "text-slate-600 hover:bg-slate-100 hover:text-slate-950",
  };

  const sizes = {
    xs: "min-h-8 px-2.5 text-xs",
    sm: "min-h-9 px-3 text-xs",
    md: "min-h-10 px-4 text-sm",
    lg: "min-h-11 px-5 text-sm",
  };

  return `${baseStyle} ${variants[variant]} ${sizes[size]} ${className}`;
}

export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className = "", variant = "primary", size = "md", loading, children, disabled, ...props }, ref) => {
    return (
      <button
        ref={ref}
        disabled={disabled || loading}
        aria-busy={loading || undefined}
        className={buttonClassName({ variant, size, className })}
        {...props}
      >
        {loading && (
          <span
            aria-hidden="true"
            className="mr-2 h-3.5 w-3.5 animate-spin rounded-full border-2 border-current border-r-transparent"
          />
        )}
        {children}
      </button>
    );
  }
);

Button.displayName = "Button";

type ButtonLinkProps = React.ComponentPropsWithoutRef<typeof Link> & {
  variant?: ButtonProps["variant"];
  size?: ButtonProps["size"];
};

export const ButtonLink = React.forwardRef<HTMLAnchorElement, ButtonLinkProps>(
  ({ className = "", variant = "primary", size = "md", children, ...props }, ref) => (
    <Link
      ref={ref}
      className={buttonClassName({ variant, size, className })}
      {...props}
    >
      {children}
    </Link>
  ),
);

ButtonLink.displayName = "ButtonLink";
