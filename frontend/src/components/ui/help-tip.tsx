"use client";

import { type ReactNode, useCallback, useEffect, useId, useRef, useState } from "react";
import { Icon } from "@/components/ui/icon";

export type HelpTipTone = "info" | "caution";

export type HelpTipProps = {
  /** 对应设置项的中文名称，用于生成清晰的无障碍按钮名称。 */
  label: string;
  /** 悬浮或键盘聚焦时展示的通俗说明。 */
  content: ReactNode;
  /** info 为中性说明（默认），caution 用于涉及重建索引、成本或风险的提示。 */
  tone?: HelpTipTone;
  className?: string;
};

// Track the single currently visible HelpTip by id so hovering a second icon closes the first immediately.
let activeHelpTip: { id: string; close: () => void } | null = null;

function supportsNativePopover(el: HTMLElement | null): el is HTMLElement & {
  showPopover: () => void;
  hidePopover: () => void;
} {
  return Boolean(el && typeof (el as HTMLElement & { showPopover?: unknown }).showPopover === "function");
}

function isTriggerClippedOrOffscreen(trigger: HTMLElement): boolean {
  const rect = trigger.getBoundingClientRect();
  // Skip unmeasured layouts (e.g. jsdom unit tests where rects are all 0).
  if (rect.width === 0 && rect.height === 0) return false;
  const vw = window.innerWidth || 1024;
  const vh = window.innerHeight || 768;
  if (rect.bottom <= 4 || rect.top >= vh - 4 || rect.right <= 4 || rect.left >= vw - 4) {
    return true;
  }
  let parent = trigger.parentElement;
  while (parent && parent !== document.body && parent !== document.documentElement) {
    const style = window.getComputedStyle(parent);
    const clipsY = style.overflowY === "auto" || style.overflowY === "scroll" || style.overflowY === "hidden" || style.overflowY === "clip";
    const clipsX = style.overflowX === "auto" || style.overflowX === "scroll" || style.overflowX === "hidden" || style.overflowX === "clip";
    if (clipsY || clipsX) {
      const pr = parent.getBoundingClientRect();
      if (pr.width > 0 && pr.height > 0) {
        if (clipsY && (rect.bottom <= pr.top + 2 || rect.top >= pr.bottom - 2)) return true;
        if (clipsX && (rect.right <= pr.left + 2 || rect.left >= pr.right - 2)) return true;
      }
    }
    parent = parent.parentElement;
  }
  return false;
}

/**
 * 设置项旁边的轻量化说明提示（Hover / Keyboard Focus Tooltip）：
 * - 视觉克制：半透明圆形提示图标，悬浮/聚焦时清晰显色；
 * - 交互纯粹：仅响应鼠标悬浮与键盘聚焦，不响应点击（防止误触周围开关或弹出偏移）；
 * - 遵循 WCAG 1.4.13（可移入浮窗文本区域、按 Escape 关闭、不抢焦点）；
 * - 使用原生 `popover="manual"` 提升至浏览器 top-layer（不被卡片/折叠区裁切），并基于
 *   实时 `getBoundingClientRect()` 做视口边界防溢出定位，避免在任意浏览器出现左上角偏移。
 */
export function HelpTip({ label, content, tone = "info", className = "" }: HelpTipProps) {
  const tipId = useId();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const tipRef = useRef<HTMLDivElement>(null);
  const openTimerRef = useRef<number | null>(null);
  const closeTimerRef = useRef<number | null>(null);
  const [open, setOpen] = useState(false);
  const [coords, setCoords] = useState<{ top: number; left: number; placement: "top" | "bottom" } | null>(null);

  const clearTimers = useCallback(() => {
    if (openTimerRef.current !== null) {
      window.clearTimeout(openTimerRef.current);
      openTimerRef.current = null;
    }
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  const computeAndApplyPosition = useCallback(() => {
    const trigger = triggerRef.current;
    const tip = tipRef.current;
    if (!trigger || !tip) return;
    const rect = trigger.getBoundingClientRect();
    const tipRect = tip.getBoundingClientRect();
    const measuredWidth = tipRect.width || tip.offsetWidth;
    const tipWidth = Math.min(320, measuredWidth > 0 ? measuredWidth : 260);
    const tipHeight = Math.max(36, tipRect.height || tip.offsetHeight || 72);
    const margin = 10;
    const gap = 8;
    const vw = window.innerWidth || 1024;
    const vh = window.innerHeight || 768;

    const fitsAbove = rect.top - tipHeight - gap >= margin;
    const fitsBelow = rect.bottom + tipHeight + gap <= vh - margin;
    const placeBelow = !fitsAbove && fitsBelow;
    const rawTop = placeBelow ? rect.bottom + gap : rect.top - tipHeight - gap;
    const top = Math.max(margin, Math.min(vh - tipHeight - margin, rawTop));
    const preferredLeft = rect.left + rect.width / 2 - tipWidth / 2;
    const left = Math.max(margin, Math.min(vw - tipWidth - margin, preferredLeft));

    tip.style.top = `${top}px`;
    tip.style.left = `${left}px`;
    tip.style.right = "auto";
    tip.style.bottom = "auto";
    setCoords({ top, left, placement: placeBelow ? "bottom" : "top" });
  }, []);

  const hideTip = useCallback(() => {
    clearTimers();
    const tip = tipRef.current;
    if (supportsNativePopover(tip)) {
      try {
        if (tip.matches(":popover-open")) tip.hidePopover();
      } catch {
        // Ignore environments without :popover-open selector support.
      }
    }
    if (activeHelpTip?.id === tipId) {
      activeHelpTip = null;
    }
    setOpen(false);
    setCoords(null);
  }, [clearTimers, tipId]);

  const showTip = useCallback(() => {
    clearTimers();
    if (activeHelpTip && activeHelpTip.id !== tipId) {
      activeHelpTip.close();
    }
    activeHelpTip = { id: tipId, close: hideTip };

    const tip = tipRef.current;
    if (supportsNativePopover(tip)) {
      try {
        if (!tip.matches(":popover-open")) tip.showPopover();
      } catch {
        // Fallback state rendering handles environments without working showPopover.
      }
    }
    setOpen(true);
    computeAndApplyPosition();
    window.requestAnimationFrame(() => computeAndApplyPosition());
  }, [clearTimers, computeAndApplyPosition, hideTip, tipId]);

  const scheduleOpen = useCallback((delayMs: number) => {
    clearTimers();
    if (delayMs <= 0) {
      showTip();
      return;
    }
    openTimerRef.current = window.setTimeout(() => {
      showTip();
    }, delayMs);
  }, [clearTimers, showTip]);

  const scheduleClose = useCallback((delayMs = 150) => {
    clearTimers();
    closeTimerRef.current = window.setTimeout(() => {
      hideTip();
    }, delayMs);
  }, [clearTimers, hideTip]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        hideTip();
      }
    };
    const onDialogCancel = (event: Event) => {
      if (event.target instanceof HTMLDialogElement) {
        event.preventDefault();
        event.stopPropagation();
        hideTip();
      }
    };
    const onViewportChange = () => {
      const trigger = triggerRef.current;
      if (trigger && isTriggerClippedOrOffscreen(trigger)) {
        hideTip();
        return;
      }
      computeAndApplyPosition();
    };
    document.addEventListener("keydown", onKeyDown, true);
    document.addEventListener("cancel", onDialogCancel, true);
    window.addEventListener("scroll", onViewportChange, true);
    window.addEventListener("resize", onViewportChange);
    return () => {
      document.removeEventListener("keydown", onKeyDown, true);
      document.removeEventListener("cancel", onDialogCancel, true);
      window.removeEventListener("scroll", onViewportChange, true);
      window.removeEventListener("resize", onViewportChange);
    };
  }, [computeAndApplyPosition, hideTip, open]);

  useEffect(() => () => {
    clearTimers();
    if (activeHelpTip?.id === tipId) {
      activeHelpTip = null;
    }
  }, [clearTimers, tipId]);

  const toneClass =
    tone === "caution"
      ? "text-amber-700/70 hover:bg-amber-50 hover:text-amber-800 focus-visible:text-amber-800"
      : "text-slate-600/65 hover:bg-slate-100 hover:text-slate-900 focus-visible:text-slate-900";

  return (
    <span className={`relative inline-flex shrink-0 items-center align-middle ${className}`}>
      <button
        ref={triggerRef}
        type="button"
        aria-describedby={tipId}
        onMouseEnter={() => scheduleOpen(110)}
        onMouseLeave={() => scheduleClose(160)}
        onFocus={() => scheduleOpen(0)}
        onBlur={() => scheduleClose(100)}
        onMouseDown={(event) => {
          // Prevent mouse click from focusing the icon or toggling adjacent labels/switches.
          event.preventDefault();
          event.stopPropagation();
        }}
        onClick={(event) => {
          event.preventDefault();
          event.stopPropagation();
        }}
        className={`-my-1 inline-flex h-6 w-6 shrink-0 cursor-help items-center justify-center rounded-full transition-colors duration-150 ${toneClass}`}
      >
        <Icon name={tone === "caution" ? "alert-circle" : "info"} className="h-3.5 w-3.5" />
        <span className="sr-only">查看「{label}」说明</span>
      </button>
      <div
        ref={tipRef}
        id={tipId}
        role="tooltip"
        data-open={open ? "true" : "false"}
        data-placement={coords?.placement ?? "top"}
        {...({ popover: "manual" } as Record<string, string>)}
        onMouseEnter={() => clearTimers()}
        onMouseLeave={() => scheduleClose(160)}
        style={{
          top: coords ? `${coords.top}px` : undefined,
          left: coords ? `${coords.left}px` : undefined,
          right: "auto",
          bottom: "auto",
          visibility: open && coords ? "visible" : "hidden",
        }}
        className="app-helptip z-[70] w-max max-w-[min(20rem,calc(100vw-1.5rem))] rounded-lg border border-slate-700/90 bg-slate-900 px-3 py-2 text-left text-xs font-normal leading-5 text-slate-50 shadow-lg"
      >
        <div className="app-helptip__inner break-words">{content}</div>
      </div>
    </span>
  );
}
