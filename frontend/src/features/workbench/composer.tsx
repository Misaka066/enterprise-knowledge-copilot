"use client";

import { type FormEvent, useEffect, useRef, useState } from "react";
import { DropdownMenu, dropdownItemClassName } from "@/components/ui/dropdown-menu";
import { Icon, IconButton } from "@/components/ui/icon";
import type { AssistantHandling, KnowledgeBase, UserBudget } from "@/lib/api/types";

function resetTime(value: string) {
  try {
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      hour: "2-digit",
      minute: "2-digit",
      month: "numeric",
      day: "numeric",
    }).format(new Date(value));
  } catch {
    return "明日北京时间 00:00";
  }
}

const HANDLING_OPTIONS: ReadonlyArray<{ value: AssistantHandling; label: string }> = [
  { value: "auto", label: "自动" },
  { value: "answer", label: "仅查资料" },
  { value: "task", label: "执行任务" },
];

function scopeLabel(
  knowledgeBases: KnowledgeBase[],
  scopeIds: string[],
  scopeLoading: boolean,
) {
  if (scopeLoading) return "正在加载资料范围";
  if (knowledgeBases.length === 0) return "当前工作区无可用资料";
  if (scopeIds.length === knowledgeBases.length) return "当前工作区全部资料";
  if (scopeIds.length === 1) return knowledgeBases.find((item) => item.id === scopeIds[0])?.name ?? "资料范围";
  return `已选 ${scopeIds.length} 个知识库`;
}

export function Composer({
  value,
  onChange,
  onSubmit,
  onStop,
  busy,
  canStop,
  budget,
  knowledgeBases,
  scopeIds,
  scopeReady,
  scopeLoading,
  onScopeIdsChange,
  scopeLocked,
  handling,
  onHandlingChange,
  alwaysShowHandling,
}: {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  onStop: () => void;
  busy: boolean;
  canStop: boolean;
  budget: UserBudget | null;
  knowledgeBases: KnowledgeBase[];
  scopeIds: string[];
  scopeReady: boolean;
  scopeLoading: boolean;
  onScopeIdsChange: (scopeIds: string[]) => void;
  scopeLocked: boolean;
  handling: AssistantHandling;
  onHandlingChange: (handling: AssistantHandling) => void;
  alwaysShowHandling: boolean;
}) {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const [composing, setComposing] = useState(false);
  const exhausted = budget?.state === "exhausted" || budget?.state === "paused";
  const label = scopeLabel(knowledgeBases, scopeIds, scopeLoading);

  useEffect(() => {
    const textarea = textareaRef.current;
    if (!textarea) return;
    const syncHeight = () => {
      textarea.style.height = "0px";
      textarea.style.height = `${Math.min(180, Math.max(40, textarea.scrollHeight))}px`;
    };
    syncHeight();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => syncHeight());
    observer.observe(textarea);
    return () => observer.disconnect();
  }, [value]);

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!value.trim() || busy || exhausted || !scopeReady) return;
    onSubmit();
  }

  return (
    <form onSubmit={submit} className="border-t border-slate-200 bg-white px-3 py-3 sm:px-5">
      {budget?.state === "warning" ? <p role="status" className="mb-2 text-xs text-amber-700">今日个人额度已使用 {Math.round(budget.ratio * 100)}%</p> : null}
      {exhausted ? <p role="alert" className="mb-2 text-xs text-red-700">今日个人额度已用尽，历史和草稿会保留。北京时间 {budget ? resetTime(budget.reset_at) : "明日 00:00"} 重置。</p> : null}
      <div className="flex items-end gap-2 rounded-xl border border-slate-300 bg-white px-2.5 py-1.5 transition-[border-color,box-shadow] focus-within:border-brand-500 focus-within:ring-2 focus-within:ring-brand-500/15">
        <textarea
          ref={textareaRef}
          aria-label="助手输入"
          value={value}
          onChange={(event) => onChange(event.target.value)}
          onCompositionStart={() => setComposing(true)}
          onCompositionEnd={() => setComposing(false)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey && !composing && !event.nativeEvent.isComposing) {
              event.preventDefault();
              if (value.trim() && !busy && !exhausted && scopeReady) onSubmit();
            }
          }}
          placeholder="提出问题，或描述需要处理的任务"
          rows={1}
          disabled={exhausted}
          className="max-h-[180px] min-h-10 min-w-0 flex-1 resize-none border-0 bg-transparent px-1.5 py-2 text-sm leading-6 text-slate-900 outline-none focus:outline-none focus-visible:outline-none placeholder:text-slate-500 disabled:text-slate-500"
        />
        <IconButton
          label={busy ? "停止" : "发送"}
          icon={busy ? "stop" : "send"}
          type={busy ? "button" : "submit"}
          onClick={busy ? onStop : undefined}
          disabled={busy ? !canStop : !value.trim() || exhausted || !scopeReady}
          className={busy ? "mb-0.5 bg-red-600 text-white hover:bg-red-700 hover:text-white" : "mb-0.5 bg-brand-600 text-white hover:bg-brand-700 hover:text-white"}
        />
      </div>
      <div className="mt-2 flex min-h-8 flex-wrap items-center gap-2 text-xs text-slate-600">
        <DropdownMenu
          ariaLabel={alwaysShowHandling ? "资料范围" : "本轮工具"}
          align="start"
          className="w-64"
          trigger={
            <button
              type="button"
              aria-label={alwaysShowHandling ? "资料范围" : "知识范围和处理方式"}
              title={
                scopeLocked
                  ? alwaysShowHandling
                    ? "首个持久化回合后，资料范围已锁定"
                    : "首个持久化回合后，资料范围已锁定，仍可切换本轮处理方式"
                  : `资料范围：${label}`
              }
              disabled={busy || scopeLoading || (scopeLocked && alwaysShowHandling)}
              className="inline-flex h-8 max-w-full items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50/80 pl-2.5 pr-3 text-xs font-medium text-slate-700 transition-colors hover:border-slate-300 hover:bg-slate-100 hover:text-slate-950 disabled:pointer-events-none disabled:opacity-60"
            >
              <Icon name="sliders" className="h-3.5 w-3.5 shrink-0 text-slate-500" />
              <span className="truncate">{label}</span>
              {!(scopeLocked && alwaysShowHandling) ? (
                <Icon name="chevron-down" className="h-3.5 w-3.5 shrink-0 text-slate-400" />
              ) : null}
            </button>
          }
        >
          <div className="px-3 pb-1 pt-2 text-xs text-slate-500">知识范围{scopeLocked ? "（已锁定）" : ""}</div>
          <button
            type="button"
            role="menuitem"
            disabled={scopeLocked}
            title={scopeLocked ? "首个持久化回合后，资料范围不能修改" : undefined}
            onClick={() => onScopeIdsChange(knowledgeBases.map((item) => item.id))}
            className={`${dropdownItemClassName} ${scopeIds.length === knowledgeBases.length ? "bg-brand-50 text-brand-700" : ""} disabled:cursor-not-allowed disabled:opacity-50`}
          >当前工作区全部资料</button>
          {knowledgeBases.map((knowledgeBase) => <button key={knowledgeBase.id} type="button" role="menuitem" disabled={scopeLocked} title={knowledgeBase.name} onClick={() => onScopeIdsChange([knowledgeBase.id])} className={`${dropdownItemClassName} truncate ${scopeIds.length === 1 && scopeIds[0] === knowledgeBase.id ? "bg-brand-50 text-brand-700" : ""} disabled:cursor-not-allowed disabled:opacity-50`}>{knowledgeBase.name}</button>)}
          {!alwaysShowHandling ? (
            <>
              <div className="mt-1 border-t border-slate-200 px-3 pb-1 pt-2 text-xs text-slate-500">本轮处理方式</div>
              {HANDLING_OPTIONS.map((option) => (
                <button
                  key={option.value}
                  type="button"
                  role="menuitem"
                  onClick={() => onHandlingChange(option.value)}
                  className={`${dropdownItemClassName} ${handling === option.value ? "bg-brand-50 text-brand-700" : ""}`}
                >
                  {option.label}
                </button>
              ))}
            </>
          ) : null}
        </DropdownMenu>
        {alwaysShowHandling ? (
          <div
            role="radiogroup"
            aria-label="处理方式"
            className="ml-auto inline-flex items-center rounded-lg border border-slate-200 bg-slate-50 p-0.5"
          >
            {HANDLING_OPTIONS.map((option) => {
              const active = handling === option.value;
              return (
                <button
                  key={option.value}
                  type="button"
                  role="radio"
                  aria-checked={active}
                  disabled={busy}
                  onClick={() => onHandlingChange(option.value)}
                  className={`h-7 rounded-md px-2.5 text-xs font-medium transition-colors disabled:pointer-events-none disabled:opacity-50 ${
                    active
                      ? "bg-white text-slate-950 shadow-card"
                      : "text-slate-600 hover:text-slate-950"
                  }`}
                >
                  {option.label}
                </button>
              );
            })}
          </div>
        ) : null}
      </div>
    </form>
  );
}
