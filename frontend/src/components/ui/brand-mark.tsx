import type { SVGProps } from "react";

type BrandMarkSize = "sm" | "md" | "lg";

const SIZE_CLASSES: Record<BrandMarkSize, string> = {
  sm: "h-7 w-7",
  md: "h-8 w-8",
  lg: "h-9 w-9",
};

/**
 * Minimalist geometric brand mark: two layered knowledge planes inside a
 * rounded square, matching public/favicon.svg verbatim.
 */
export function BrandMark({
  size = "md",
  className = "",
  ...props
}: { size?: BrandMarkSize } & Omit<SVGProps<SVGSVGElement>, "children">) {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 32 32"
      fill="none"
      className={`${SIZE_CLASSES[size]} shrink-0 ${className}`}
      {...props}
    >
      <rect width="32" height="32" rx="7" fill="currentColor" className="text-brand-600" />
      <rect x="12" y="7" width="12.5" height="15" rx="2.5" fill="#ffffff" fillOpacity="0.34" />
      <rect x="7.5" y="10" width="12.5" height="15" rx="2.5" fill="#ffffff" />
      <rect x="10.5" y="14.2" width="6.5" height="1.8" rx="0.9" fill="currentColor" className="text-brand-600" />
      <rect x="10.5" y="18" width="4.4" height="1.8" rx="0.9" fill="currentColor" fillOpacity="0.65" className="text-brand-600" />
    </svg>
  );
}
