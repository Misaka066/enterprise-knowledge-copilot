"use client";

import React, {
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import type { ProviderConnection } from "@/lib/api/types";
import { HelpTip, type HelpTipTone } from "@/components/ui/help-tip";
import { Icon } from "@/components/ui/icon";

type ModelOption = {
  id: string;
  badge: string;
  verified: boolean;
  discovered: boolean;
};

export interface ModelComboboxProps {
  label: string;
  tooltip?: ReactNode;
  tooltipTone?: HelpTipTone;
  connection?: ProviderConnection | null;
  models?: string[];
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  placeholder?: string;
  helperText?: string;
  error?: string;
  containerClassName?: string;
  id?: string;
  required?: boolean;
}

export function ModelCombobox({
  label,
  tooltip,
  tooltipTone,
  connection,
  models,
  value,
  onChange,
  disabled = false,
  placeholder,
  helperText,
  error,
  containerClassName = "w-full",
  id,
  required,
}: ModelComboboxProps) {
  const generatedId = useId();
  const inputId = id ?? generatedId;
  const listboxId = `${inputId}-listbox`;
  const messageId = `${inputId}-message`;

  const anchorRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);

  const [mounted, setMounted] = useState(false);
  const [open, setOpen] = useState(false);
  const [filterActive, setFilterActive] = useState(false);
  const [activeIndex, setActiveIndex] = useState(-1);
  const [position, setPosition] = useState<{
    top: number;
    left: number;
    width: number;
    maxHeight: number;
    visibility: "hidden" | "visible";
  }>({ top: 0, left: 0, width: 280, maxHeight: 280, visibility: "hidden" });

  useEffect(() => setMounted(true), []);

  const options = useMemo<ModelOption[]>(() => {
    const discoveredSet = new Set(connection?.discovered_models ?? []);
    const verifiedSet = new Set(connection?.verified_models ?? []);
    const rawList = connection
      ? connection.available_models
      : (models ?? []);
    const unique = Array.from(new Set(rawList.map((item) => item.trim()).filter(Boolean)));
    const mapped = unique.map((modelId) => {
      const discovered = discoveredSet.has(modelId);
      const verified = verifiedSet.has(modelId);
      const badge =
        discovered && verified
          ? "目录 · 已验证"
          : verified
            ? "已验证"
            : discovered
              ? "供应商目录"
              : "候选";
      return { id: modelId, badge, verified, discovered };
    });
    // Verified models first, then alphabetical for predictable scanning.
    mapped.sort((a, b) => {
      if (a.verified !== b.verified) return a.verified ? -1 : 1;
      return a.id.localeCompare(b.id);
    });
    return mapped;
  }, [connection, models]);

  const query = filterActive ? value.trim().toLowerCase() : "";
  const filteredOptions = useMemo(() => {
    if (!query) return options;
    return options.filter((option) => option.id.toLowerCase().includes(query));
  }, [options, query]);

  const close = useCallback(() => {
    setOpen(false);
    setFilterActive(false);
    setActiveIndex(-1);
  }, []);

  const openDropdown = useCallback(
    (withFilter: boolean) => {
      if (disabled) return;
      setFilterActive(withFilter);
      setOpen(true);
    },
    [disabled],
  );

  const reposition = useCallback(() => {
    const anchor = anchorRef.current;
    const panel = listRef.current;
    if (!anchor || !panel) return;
    const safe = 8;
    const gap = 4;
    const rect = anchor.getBoundingClientRect();
    const width = Math.max(rect.width, 220);
    const preferredHeight = Math.min(panel.scrollHeight || 280, 280);
    const roomBelow = window.innerHeight - rect.bottom - safe;
    const roomAbove = rect.top - safe;
    const openAbove = roomBelow < Math.min(preferredHeight, 180) && roomAbove > roomBelow;
    const maxHeight = Math.min(280, Math.max(120, (openAbove ? roomAbove : roomBelow) - gap));
    const left = Math.max(safe, Math.min(rect.left, window.innerWidth - width - safe));
    const actualHeight = Math.min(panel.offsetHeight || preferredHeight, maxHeight);
    const top = openAbove
      ? Math.max(safe, rect.top - actualHeight - gap)
      : Math.min(window.innerHeight - safe, rect.bottom + gap);
    setPosition({ top, left, width, maxHeight, visibility: "visible" });
  }, []);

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
  }, [open, reposition, filteredOptions.length]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node;
      if (!anchorRef.current?.contains(target) && !listRef.current?.contains(target)) {
        close();
      }
    };
    document.addEventListener("pointerdown", onPointerDown);
    return () => document.removeEventListener("pointerdown", onPointerDown);
  }, [close, open]);

  useEffect(() => {
    if (disabled && open) close();
  }, [close, disabled, open]);

  useEffect(() => {
    if (activeIndex >= filteredOptions.length) {
      setActiveIndex(filteredOptions.length ? 0 : -1);
    }
  }, [activeIndex, filteredOptions.length]);

  function selectOption(modelId: string) {
    onChange(modelId);
    close();
    inputRef.current?.focus();
  }

  function handleKeyDown(event: React.KeyboardEvent<HTMLInputElement>) {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (!open) {
        openDropdown(false);
        setActiveIndex(filteredOptions.length ? 0 : -1);
      } else if (filteredOptions.length) {
        setActiveIndex((prev) => (prev + 1) % filteredOptions.length);
      }
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      if (!open) {
        openDropdown(false);
        setActiveIndex(filteredOptions.length ? filteredOptions.length - 1 : -1);
      } else if (filteredOptions.length) {
        setActiveIndex((prev) => (prev <= 0 ? filteredOptions.length - 1 : prev - 1));
      }
      return;
    }
    if (event.key === "Enter" && open && activeIndex >= 0 && filteredOptions[activeIndex]) {
      event.preventDefault();
      selectOption(filteredOptions[activeIndex].id);
      return;
    }
    if (event.key === "Escape" && open) {
      event.preventDefault();
      event.stopPropagation();
      close();
      return;
    }
    if (event.key === "Tab" && open) {
      close();
    }
  }

  const effectivePlaceholder =
    placeholder ??
    (connection
      ? options.length
        ? "下拉选择或输入关键词搜索模型"
        : "手动填写模型 ID"
      : "请先选择连接或手动填写模型 ID");

  const effectiveHelperText =
    helperText ??
    (connection
      ? options.length
        ? `已发现 ${options.length} 个模型，点击右侧箭头可下拉查看全部，也可直接手动填写。`
        : "当前连接尚未获取到模型目录，可前往「模型与连接」刷新或手动填写模型 ID。"
      : undefined);

  const describedBy = error || effectiveHelperText ? messageId : undefined;
  const activeOptionId =
    open && activeIndex >= 0 && filteredOptions[activeIndex]
      ? `${listboxId}-opt-${activeIndex}`
      : undefined;

  return (
    <div className={`flex min-w-0 flex-col gap-1.5 ${containerClassName}`}>
      <div className="flex min-w-0 items-center gap-1">
        <label htmlFor={inputId} className="min-w-0 text-xs font-medium text-slate-700">
          {label}
        </label>
        {tooltip ? <HelpTip label={label} content={tooltip} tone={tooltipTone} /> : null}
      </div>

      <div ref={anchorRef} className="relative flex min-w-0 items-center">
        <input
          ref={inputRef}
          id={inputId}
          type="text"
          role="combobox"
          aria-expanded={open}
          aria-controls={listboxId}
          aria-autocomplete="list"
          aria-activedescendant={activeOptionId}
          aria-invalid={error ? true : undefined}
          aria-describedby={describedBy}
          autoComplete="off"
          autoCorrect="off"
          autoCapitalize="none"
          spellCheck={false}
          required={required}
          disabled={disabled}
          value={value}
          placeholder={effectivePlaceholder}
          onFocus={() => {
            if (!disabled && options.length > 0) openDropdown(false);
          }}
          onChange={(event) => {
            onChange(event.target.value);
            if (!disabled) {
              setFilterActive(true);
              setOpen(true);
              setActiveIndex(0);
            }
          }}
          onKeyDown={handleKeyDown}
          className={`min-h-10 w-full min-w-0 rounded-lg border bg-white py-2 pl-3 pr-10 text-sm text-slate-950 transition-[border-color,box-shadow,background-color] duration-150 placeholder:text-slate-500 focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/15 focus-visible:outline-none disabled:cursor-not-allowed disabled:bg-slate-100 disabled:text-slate-500 ${
            error
              ? "border-red-300 focus:border-red-500 focus:ring-red-500/15"
              : "border-slate-300 hover:border-slate-400"
          }`}
        />
        <button
          type="button"
          tabIndex={-1}
          disabled={disabled}
          aria-label={`展开「${label}」模型列表`}
          onMouseDown={(event) => event.preventDefault()}
          onClick={() => {
            if (open) {
              close();
            } else {
              openDropdown(false);
              inputRef.current?.focus();
            }
          }}
          className="absolute right-1.5 inline-flex h-7 w-7 items-center justify-center rounded-md text-slate-500 transition-colors hover:bg-slate-100 hover:text-slate-800 disabled:pointer-events-none disabled:opacity-45"
        >
          <Icon
            name="chevron-down"
            size="sm"
            className={`transition-transform duration-150 ${open ? "rotate-180" : ""}`}
          />
        </button>
      </div>

      {error ? (
        <p id={messageId} className="animate-fade-in text-xs font-medium text-red-700 [overflow-wrap:anywhere]">
          {error}
        </p>
      ) : effectiveHelperText ? (
        <p id={messageId} className="text-xs leading-relaxed text-slate-600 [overflow-wrap:anywhere]">
          {effectiveHelperText}
        </p>
      ) : null}

      {mounted && open
        ? createPortal(
            <div
              ref={listRef}
              id={listboxId}
              role="listbox"
              aria-label={`${label}候选模型`}
              className="fixed z-[80] flex flex-col overflow-hidden rounded-lg border border-slate-200 bg-white shadow-elevated"
              style={{
                top: position.top,
                left: position.left,
                width: position.width,
                maxWidth: "calc(100vw - 16px)",
                maxHeight: position.maxHeight,
                visibility: position.visibility,
              }}
            >
              <div className="flex items-center justify-between gap-2 border-b border-slate-100 bg-slate-50/90 px-3 py-1.5 text-[11px] text-slate-600">
                <span>
                  {options.length
                    ? query
                      ? `匹配 ${filteredOptions.length} / ${options.length} 个模型`
                      : `共 ${options.length} 个已获取模型`
                    : "暂无已获取模型"}
                </span>
                {query ? (
                  <button
                    type="button"
                    onMouseDown={(event) => event.preventDefault()}
                    onClick={() => setFilterActive(false)}
                    className="font-medium text-brand-700 hover:text-brand-800"
                  >
                    显示全部
                  </button>
                ) : null}
              </div>

              <div className="app-scroller flex-1 overflow-y-auto p-1">
                {filteredOptions.length ? (
                  filteredOptions.map((option, index) => {
                    const selected = option.id === value.trim();
                    const active = index === activeIndex;
                    return (
                      <div
                        key={option.id}
                        id={`${listboxId}-opt-${index}`}
                        role="option"
                        aria-selected={selected}
                        onMouseEnter={() => setActiveIndex(index)}
                        onMouseDown={(event) => event.preventDefault()}
                        onClick={() => selectOption(option.id)}
                        className={`flex cursor-pointer items-center justify-between gap-2 rounded-md px-2.5 py-2 text-left text-sm transition-colors ${
                          active
                            ? "bg-brand-50 text-brand-950"
                            : selected
                              ? "bg-slate-50 text-slate-950"
                              : "text-slate-800 hover:bg-slate-50"
                        }`}
                      >
                        <span className="min-w-0 truncate font-mono text-xs">{option.id}</span>
                        <span className="flex shrink-0 items-center gap-1.5">
                          <span
                            className={`rounded px-1.5 py-0.5 text-[11px] ${
                              option.verified
                                ? "bg-emerald-50 text-emerald-700"
                                : "bg-slate-100 text-slate-600"
                            }`}
                          >
                            {option.badge}
                          </span>
                          {selected ? <Icon name="check" size="xs" className="text-brand-600" /> : null}
                        </span>
                      </div>
                    );
                  })
                ) : (
                  <div className="px-3 py-3 text-xs leading-relaxed text-slate-500">
                    {options.length
                      ? `未找到包含「${value.trim()}」的目录模型，可直接按回车或保持输入作为自定义模型 ID。`
                      : "尚未从供应商拉取到模型列表，请点击「刷新模型列表」或直接手动填写模型 ID。"}
                  </div>
                )}
              </div>
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}
