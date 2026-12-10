"use client";

import { type FormEvent, useState } from "react";
import type { ClarificationKind, ClarificationOption } from "@/lib/api/types";

export type Clarification =
  | {
      kind: "route";
      input: string;
      localMessageId: string;
      message: string;
      options: ClarificationOption[];
      /** U-01: what is missing; absent on servers before batch E. */
      routeKind?: ClarificationKind;
      ticketKey?: string;
      needsTicketKey?: boolean;
    }
  | {
      kind: "scope";
      input: string;
      localMessageId: string;
      message: string;
      options: Array<{ id: string; name: string }>;
    }
  | {
      // U-04: the task path was denied but the backend offered an answer
      // fallback. The question is kept so the user can switch to a lookup
      // without retyping; no task is retried automatically.
      kind: "fallback";
      input: string;
      localMessageId: string;
      message: string;
      code: string;
    }
  | null;

// Same shape the backend accepts for resolved_ticket_key.
const TICKET_KEY = /^(?:[A-Z][A-Z0-9]{1,15}-\d{1,12}|IT-[A-F0-9]{8})$/;

export function normaliseTicketKey(value: string): string | null {
  const key = value.trim().toUpperCase();
  return TICKET_KEY.test(key) ? key : null;
}

const buttonClass = "min-h-9 rounded-lg border border-amber-300 bg-white px-3 text-sm font-medium text-amber-950 hover:bg-amber-100 disabled:opacity-50";
const quietButtonClass = "min-h-9 rounded-lg px-3 text-sm font-medium text-amber-900 hover:bg-amber-100 disabled:opacity-50";

function TicketKeyForm({ busy, onSubmit }: { busy: boolean; onSubmit: (key: string) => void }) {
  const [value, setValue] = useState("");
  const [invalid, setInvalid] = useState(false);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const key = normaliseTicketKey(value);
    setInvalid(!key);
    if (key) onSubmit(key);
  };
  return (
    <form onSubmit={submit} className="mt-3 flex flex-wrap items-center gap-2">
      <label className="sr-only" htmlFor="clarification-ticket-key">工单号</label>
      <input
        id="clarification-ticket-key"
        value={value}
        onChange={(event) => setValue(event.target.value)}
        placeholder="例如 IT-101"
        aria-invalid={invalid || undefined}
        className="min-h-9 w-40 rounded-lg border border-amber-300 bg-white px-3 text-sm text-slate-900 focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/15 focus-visible:outline-none"
      />
      <button type="submit" disabled={busy || !value.trim()} className={buttonClass}>继续</button>
      {invalid ? <p role="alert" className="w-full text-xs text-red-700">工单号格式不正确，例如 IT-101。</p> : null}
    </form>
  );
}

/**
 * U-01: the question names what is missing. A ticket number the user types
 * answers "which ticket" only; the original wording still decides the action,
 * and any write still waits for approval. Every kind can be cancelled.
 */
export function ClarificationPanel({
  clarification,
  busy,
  onRouteOption,
  onTicketKey,
  onScope,
  onFallback,
  onDismiss,
}: {
  clarification: NonNullable<Clarification>;
  busy: boolean;
  onRouteOption: (option: ClarificationOption) => void;
  onTicketKey: (key: string) => void;
  onScope: (knowledgeBaseId: string) => void;
  onFallback: () => void;
  onDismiss: () => void;
}) {
  return (
    <section aria-label="需要补充信息" className="max-w-[620px] rounded-lg border border-amber-200 bg-amber-50/80 px-4 py-3.5">
      <p className="text-sm leading-6 text-amber-950">{clarification.message}</p>
      {clarification.kind === "fallback" ? <p className="mt-1 text-xs leading-5 text-amber-900">可以保留这个问题，改为只在你有权限的资料范围内查找处理方法；不会创建任务。</p> : null}
      {clarification.kind === "route" && clarification.needsTicketKey ? <TicketKeyForm busy={busy} onSubmit={onTicketKey} /> : null}
      <div className="mt-3 flex flex-wrap gap-2">
        {clarification.kind === "route"
          ? clarification.options.map((option, index) => <button key={`${option.handling}-${index}`} type="button" disabled={busy} onClick={() => onRouteOption(option)} className={buttonClass}>{option.label}</button>)
          : null}
        {clarification.kind === "scope"
          ? clarification.options.map((option) => <button key={option.id} type="button" disabled={busy} onClick={() => onScope(option.id)} className={buttonClass}>{option.name}</button>)
          : null}
        {clarification.kind === "fallback" ? <button type="button" disabled={busy} onClick={onFallback} className={buttonClass}>改为查资料</button> : null}
        <button type="button" disabled={busy} onClick={onDismiss} className={quietButtonClass}>取消</button>
      </div>
    </section>
  );
}
