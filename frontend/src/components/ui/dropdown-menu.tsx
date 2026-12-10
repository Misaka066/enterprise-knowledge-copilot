"use client";

import {
  cloneElement,
  createContext,
  isValidElement,
  ReactElement,
  ReactNode,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { usePathname } from "next/navigation";

type OverlayContextValue = { openId: string | null; setOpenId: (id: string | null) => void };
const OverlayContext = createContext<OverlayContextValue | null>(null);

export function OverlayProvider({ children }: { children: ReactNode }) {
  const [openId, setOpenId] = useState<string | null>(null);
  const pathname = usePathname();
  useEffect(() => setOpenId(null), [pathname]);
  return <OverlayContext.Provider value={{ openId, setOpenId }}>{children}</OverlayContext.Provider>;
}

type DropdownMenuProps = {
  trigger: ReactElement;
  children: ReactNode;
  align?: "start" | "end";
  className?: string;
  ariaLabel?: string;
};

export function DropdownMenu({ trigger, children, align = "end", className = "w-52", ariaLabel }: DropdownMenuProps) {
  const overlay = useContext(OverlayContext);
  if (!overlay) throw new Error("DropdownMenu 必须在 OverlayProvider 内使用");
  const id = useId();
  const open = overlay.openId === id;
  const triggerRef = useRef<HTMLElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const [mounted, setMounted] = useState(false);
  const [position, setPosition] = useState({ top: 8, left: 8, maxHeight: 320, visibility: "hidden" as "hidden" | "visible" });

  useEffect(() => setMounted(true), []);
  const close = useCallback((restoreFocus = false) => {
    overlay.setOpenId(null);
    if (restoreFocus) window.requestAnimationFrame(() => triggerRef.current?.focus());
  }, [overlay]);

  const reposition = useCallback(() => {
    const anchor = triggerRef.current;
    const menu = menuRef.current;
    if (!anchor || !menu) return;
    const safe = 8;
    const gap = 6;
    const rect = anchor.getBoundingClientRect();
    const width = menu.offsetWidth;
    const height = menu.offsetHeight;
    const roomBelow = window.innerHeight - rect.bottom - safe;
    const roomAbove = rect.top - safe;
    const openAbove = roomBelow < Math.min(height, 240) && roomAbove > roomBelow;
    const maxHeight = Math.max(0, (openAbove ? roomAbove : roomBelow) - gap);
    const desiredLeft = align === "end" ? rect.right - width : rect.left;
    const left = Math.max(safe, Math.min(desiredLeft, window.innerWidth - width - safe));
    const top = openAbove
      ? Math.max(safe, rect.top - Math.min(height, maxHeight) - gap)
      : Math.min(window.innerHeight - safe, rect.bottom + gap);
    setPosition({ top, left, maxHeight, visibility: "visible" });
  }, [align]);

  useLayoutEffect(() => {
    if (!open) return;
    setPosition((current) => ({ ...current, visibility: "hidden" }));
    reposition();
    const update = () => reposition();
    window.addEventListener("resize", update);
    window.addEventListener("scroll", update, true);
    return () => {
      window.removeEventListener("resize", update);
      window.removeEventListener("scroll", update, true);
    };
  }, [open, reposition]);

  useEffect(() => {
    if (!open) return;
    const pointerDown = (event: PointerEvent) => {
      const target = event.target as Node;
      if (!menuRef.current?.contains(target) && !triggerRef.current?.contains(target)) close(false);
    };
    document.addEventListener("pointerdown", pointerDown);
    return () => document.removeEventListener("pointerdown", pointerDown);
  }, [close, open]);

  useEffect(() => {
    if (!open) return;
    const keyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        close(true);
        return;
      }
      // Tab 不应停留在已打开的菜单上:关闭并让焦点自然移动。
      if (event.key === "Tab") close(false);
    };
    document.addEventListener("keydown", keyDown, true);
    return () => document.removeEventListener("keydown", keyDown, true);
  }, [close, open]);

  function focusItem(which: "first" | "last" | "next" | "previous") {
    const items = Array.from(menuRef.current?.querySelectorAll<HTMLElement>('[role="menuitem"]:not([aria-disabled="true"])') ?? []);
    if (!items.length) return;
    const active = items.indexOf(document.activeElement as HTMLElement);
    const index = which === "first" ? 0 : which === "last" ? items.length - 1 : which === "next" ? (active + 1 + items.length) % items.length : (active - 1 + items.length) % items.length;
    items[index]?.focus();
  }

  const triggerElement = isValidElement(trigger) ? cloneElement(trigger as ReactElement<Record<string, unknown>>, {
    ref: (node: HTMLElement | null) => { triggerRef.current = node; },
    "aria-haspopup": "menu",
    "aria-expanded": open,
    onClick: (event: React.MouseEvent<HTMLElement>) => {
      (trigger.props as { onClick?: (event: React.MouseEvent<HTMLElement>) => void }).onClick?.(event);
      if (!event.defaultPrevented) overlay.setOpenId(open ? null : id);
    },
    onKeyDown: (event: React.KeyboardEvent<HTMLElement>) => {
      (trigger.props as { onKeyDown?: (event: React.KeyboardEvent<HTMLElement>) => void }).onKeyDown?.(event);
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        overlay.setOpenId(id);
        window.requestAnimationFrame(() => focusItem(event.key === "ArrowDown" ? "first" : "last"));
      }
    },
  }) : trigger;

  return <>
    {triggerElement}
    {mounted && open ? createPortal(
      <div
        ref={menuRef}
        role="menu"
        aria-label={ariaLabel}
        className={`fixed z-[70] overflow-y-auto rounded-lg border border-slate-200 bg-white p-1.5 shadow-elevated ${className}`}
        style={{ ...position, maxWidth: "calc(100vw - 16px)" }}
        onClick={(event) => {
          const item = (event.target as HTMLElement).closest('[role="menuitem"]');
          if (!item) return;
          // data-menu-keep-open 的项(如"复制 ID")点击后需要停留展示反馈。
          if (item.closest("[data-menu-keep-open]")) return;
          // 激活项即将卸载;把焦点还给 trigger,避免键盘焦点掉到 <body>。
          const focusInMenu =
            document.activeElement instanceof HTMLElement &&
            menuRef.current?.contains(document.activeElement);
          close(Boolean(focusInMenu));
        }}
        onKeyDown={(event) => {
          if (event.key === "ArrowDown") { event.preventDefault(); focusItem("next"); }
          else if (event.key === "ArrowUp") { event.preventDefault(); focusItem("previous"); }
          else if (event.key === "Home") { event.preventDefault(); focusItem("first"); }
          else if (event.key === "End") { event.preventDefault(); focusItem("last"); }
        }}
      >{children}</div>,
      document.body,
    ) : null}
  </>;
}

export const dropdownItemClassName = "block min-h-9 w-full rounded-md px-3 py-2 text-left text-sm text-slate-700 hover:bg-slate-100 hover:text-slate-950 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500";
