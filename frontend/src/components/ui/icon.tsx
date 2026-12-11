import { forwardRef, type ButtonHTMLAttributes, type ReactNode, type SVGProps } from "react";

export type IconName =
  | "activity"
  | "alert"
  | "alert-circle"
  | "arrow-left"
  | "book"
  | "check"
  | "check-circle"
  | "chevron-down"
  | "chevron-left"
  | "chevron-right"
  | "close"
  | "copy"
  | "database"
  | "document"
  | "edit"
  | "external-link"
  | "eye"
  | "eye-off"
  | "filter"
  | "folder"
  | "history"
  | "info"
  | "library"
  | "memory"
  | "menu"
  | "more"
  | "new-message"
  | "panel-right"
  | "plus"
  | "refresh"
  | "search"
  | "send"
  | "settings"
  | "sliders"
  | "stop"
  | "task"
  | "thumb-down"
  | "thumb-up"
  | "trash"
  | "upload"
  | "users"
  | "workspace";

const paths: Record<IconName, ReactNode> = {
  activity: <path d="M3 12h4l3-7 4 14 3-7h4" />,
  alert: <path d="M12 9v4m0 4h.01M10.3 4.8 3.2 17a2 2 0 0 0 1.7 3h14.2a2 2 0 0 0 1.7-3L13.7 4.8a2 2 0 0 0-3.4 0Z" />,
  "alert-circle": <path d="M12 8v4.5m0 3.5h.01M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z" />,
  "arrow-left": <path d="m14.5 5-7 7 7 7M8 12h12" />,
  book: <path d="M5 4.5A2.5 2.5 0 0 1 7.5 2H20v17H7.5A2.5 2.5 0 0 0 5 21.5v-17ZM5 18.5A2.5 2.5 0 0 1 7.5 16H20M9 6h7" />,
  check: <path d="m5 12 4.5 4.5L19 7" />,
  "check-circle": <path d="m8.5 12.2 2.3 2.3 4.7-5M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z" />,
  "chevron-down": <path d="m7 10 5 5 5-5" />,
  "chevron-left": <path d="m15 18-6-6 6-6" />,
  "chevron-right": <path d="m9 18 6-6-6-6" />,
  close: <path d="m6 6 12 12M18 6 6 18" />,
  copy: <path d="M9 9h10v11H9V9Zm-4 6H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1" />,
  database: <path d="M4 7c0 1.7 3.6 3 8 3s8-1.3 8-3-3.6-3-8-3-8 1.3-8 3Zm0 0v5c0 1.7 3.6 3 8 3s8-1.3 8-3V7M4 12v5c0 1.7 3.6 3 8 3s8-1.3 8-3v-5" />,
  document: <path d="M6 3h8l4 4v14H6V3Zm8 0v5h5M9 12h6M9 16h6" />,
  edit: <path d="m4 16.5-.8 3.3 3.3-.8L18 7.5 15.5 5 4 16.5ZM14 6.5l2.5 2.5" />,
  "external-link": <path d="M14 5h5v5M19 5l-8 8M17 13v5a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V9a2 2 0 0 1 2-2h5" />,
  eye: <path d="M3 12s3.2-5 9-5 9 5 9 5-3.2 5-9 5-9-5-9-5Zm9 2.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5Z" />,
  "eye-off": <path d="m4 4 16 16M10.6 6.3A10.7 10.7 0 0 1 12 6c5.8 0 9 6 9 6a16.2 16.2 0 0 1-3.1 3.6M6.1 8.1A16.7 16.7 0 0 0 3 12s3.2 6 9 6c1.2 0 2.3-.2 3.3-.6M9.8 9.8a3 3 0 0 0 4.2 4.2" />,
  filter: <path d="M4 5h16l-6 7v5l-4 2v-7L4 5Z" />,
  folder: <path d="M3.5 6.5h6l2 2H20a1.5 1.5 0 0 1 1.5 1.5v8A1.5 1.5 0 0 1 20 19.5H4A1.5 1.5 0 0 1 2.5 18V8a1.5 1.5 0 0 1 1-1.5Z" />,
  history: <path d="M4 12a8 8 0 1 0 2.3-5.7L4 8.5M4 4v4.5h4.5M12 7v5l3 2" />,
  info: <path d="M12 16v-4.5m0-3.5h.01M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z" />,
  library: <path d="M4 4.5h13v15H4v-15Zm13 3H20v12h-3M8 8h5M8 12h5" />,
  memory: <path d="M9 4a3 3 0 0 0-3 3v1a3 3 0 0 0-2 2.8V13a3 3 0 0 0 2 2.8V17a3 3 0 0 0 5 2.2V4.8A3 3 0 0 0 9 4Zm6 0a3 3 0 0 1 3 3v1a3 3 0 0 1 2 2.8V13a3 3 0 0 1-2 2.8V17a3 3 0 0 1-5 2.2V4.8A3 3 0 0 1 15 4Z" />,
  menu: <path d="M4 7h16M4 12h16M4 17h16" />,
  more: <path d="M5 12h.01M12 12h.01M19 12h.01" />,
  "new-message": <path d="M5 5h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H9l-4 3v-3.5A2 2 0 0 1 3 15V7a2 2 0 0 1 2-2Zm7 3v6M9 11h6" />,
  "panel-right": <path d="M4 5h16v14H4V5Zm10 0v14M7 9h4M7 12h4" />,
  plus: <path d="M12 5v14M5 12h14" />,
  refresh: <path d="M20 12a8 8 0 0 0-14.6-4.5L4 9M4 4v5h5M4 12a8 8 0 0 0 14.6 4.5L20 15M20 20v-5h-5" />,
  search: <path d="m20 20-4.3-4.3M10.8 18a7.2 7.2 0 1 1 0-14.4 7.2 7.2 0 0 1 0 14.4Z" />,
  send: <path d="m4 4 16 8-16 8 3-8-3-8Zm3 8h13" />,
  settings: <path d="M12 15.5a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7Zm7-3.5 2-1-2-3-2.2.4A7.4 7.4 0 0 0 15 6.2L14 4h-4L9 6.2a7.4 7.4 0 0 0-1.8 1.2L5 7 3 10l2 1a7.7 7.7 0 0 0 0 2l-2 1 2 3 2.2-.4A7.4 7.4 0 0 0 9 17.8l1 2.2h4l1-2.2a7.4 7.4 0 0 0 1.8-1.2l2.2.4 2-3-2-1a7.7 7.7 0 0 0 0-2Z" />,
  sliders: <path d="M4 7h16M7 4v6M4 17h16M16 14v6" />,
  stop: <path d="M7 7h10v10H7V7Z" />,
  task: <path d="M8 4h8l1 2h3v14H4V6h3l1-2Zm1 8 2 2 4-4" />,
  "thumb-down": <path d="M8 4h9.6a2 2 0 0 1 1.9 1.3l1.2 3.6a2 2 0 0 1-.1 1.5L18.5 15H14l.6 3.1A2.5 2.5 0 0 1 12.1 21L8 15V4ZM4 4h4v11H4V4Z" />,
  "thumb-up": <path d="M8 20h9.6a2 2 0 0 0 1.9-1.3l1.2-3.6a2 2 0 0 0-.1-1.5L18.5 9H14l.6-3.1A2.5 2.5 0 0 0 12.1 3L8 9v11ZM4 9h4v11H4V9Z" />,
  trash: <path d="M4 7h16M9 7V4h6v3m3 0-1 14H7L6 7m4 4v6m4-6v6" />,
  upload: <path d="M12 16V4m0 0L8 8m4-4 4 4M5 14v5h14v-5" />,
  users: <path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8Zm13 10v-2a4 4 0 0 0-3-3.9M16 3.1a4 4 0 0 1 0 7.8" />,
  workspace: <path d="M4 5h16v14H4V5Zm0 5h16M9 5v14" />,
};

type IconSize = "xs" | "sm" | "md" | "lg";

const ICON_SIZE_CLASSES: Record<IconSize, string> = {
  xs: "h-3.5 w-3.5",
  sm: "h-4 w-4",
  md: "h-5 w-5",
  lg: "h-6 w-6",
};

const HAS_EXPLICIT_SIZE_RE = /(?:^|\s)(?:[a-z0-9-]+:)?(?:h|w|size)-/;

export function Icon({
  name,
  size,
  className = "",
  ...props
}: { name: IconName; size?: IconSize } & SVGProps<SVGSVGElement>) {
  const sizeClass = size
    ? ICON_SIZE_CLASSES[size]
    : HAS_EXPLICIT_SIZE_RE.test(className)
      ? ""
      : ICON_SIZE_CLASSES.md;
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      className={`${sizeClass} shrink-0 ${className}`.trim()}
      {...props}
    >
      {paths[name]}
    </svg>
  );
}

export const IconButton = forwardRef<
  HTMLButtonElement,
  Omit<ButtonHTMLAttributes<HTMLButtonElement>, "children"> & { label: string; icon: IconName; iconSize?: IconSize }
>(function IconButton({ label, icon, iconSize = "sm", className = "", ...props }, ref) {
  const sizeClass = HAS_EXPLICIT_SIZE_RE.test(className) ? "" : "h-9 w-9";
  return (
    <button
      ref={ref}
      type="button"
      aria-label={label}
      title={label}
      className={`inline-flex ${sizeClass} shrink-0 items-center justify-center rounded-lg text-slate-600 transition-[background-color,color,transform] duration-150 hover:bg-slate-100 hover:text-slate-950 active:translate-y-px disabled:pointer-events-none disabled:opacity-45 ${className}`.trim()}
      {...props}
    >
      <Icon name={icon} size={iconSize} />
    </button>
  );
});

IconButton.displayName = "IconButton";
