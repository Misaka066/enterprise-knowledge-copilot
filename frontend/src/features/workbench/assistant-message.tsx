"use client";

import Link from "next/link";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { DropdownMenu, dropdownItemClassName } from "@/components/ui/dropdown-menu";
import { Icon, IconButton } from "@/components/ui/icon";
import { formatDurationMs } from "@/components/trace-waterfall";
import type { Citation, FeedbackCaseReporterView, IssueReportReason, Message, MessageFeedback } from "@/lib/api/types";
import { citationNeedsRecheck, conflictingCitationFiles, verificationNote } from "@/features/workbench/evidence";

type FeedbackState = "idle" | "saving" | "saved" | "error";
export type { MessageFeedback };
// rate: delivered answer; report: refusal/failure; both: delivered partial
// answer (verified claims plus a stated gap); none: cancelled turn.
export type FeedbackMode = "rate" | "report" | "both" | "none";

// Mirrors backend/app/services/feedback_service.py: these reasons end in a
// refusal or failure notice, so the message takes an issue report, not a rating.
const UNRESOLVED_REASONS = new Set([
  "budget_exhausted",
  "call_limit_reached",
  "context_budget_exhausted",
  "coverage_incomplete",
  "generation_failed",
  "model_pricing_not_configured",
  "embedding_connection_not_configured",
  "embedding_price_not_approved",
  "embedding_model_unavailable",
  "no_context",
  "answer_not_grounded",
  "verifier_unavailable",
  "workspace_budget_circuit",
]);
const SYSTEM_FAILURE_REASONS = new Set([
  "budget_exhausted",
  "call_limit_reached",
  // Evidence existed but no complete chunk fit max_prompt_tokens: a
  // configuration problem, not a knowledge gap.
  "context_budget_exhausted",
  "generation_failed",
  "model_pricing_not_configured",
  "embedding_connection_not_configured",
  "embedding_price_not_approved",
  "embedding_model_unavailable",
  "verifier_unavailable",
  "workspace_budget_circuit",
]);
const KNOWLEDGE_GAP_REPORTS: Array<{ reason: IssueReportReason; label: string }> = [
  { reason: "wrong_refusal", label: "知识库里应该有相关资料" },
  { reason: "missing_knowledge", label: "资料确实缺失，需要补充" },
  { reason: "partial_answer", label: "只回答了一部分" },
];
const SYSTEM_FAILURE_REPORTS: Array<{ reason: IssueReportReason; label: string }> = [
  { reason: "system_error", label: "处理失败，仍需要这个答案" },
];
const REFUSAL_NOTICES = new Set([
  "本轮未检索到可用资料，暂时无法回答。请核对知识库范围或换一种问法。",
  "本轮已检索到候选资料，但尚未确认能支持回答的依据，暂时无法回答。请核对相关文档或补充问题条件。",
  "未在知识库中找到与问题相关的内容，无法基于知识库回答。",
]);

function isSystemFailureReason(reason: string): boolean {
  return SYSTEM_FAILURE_REASONS.has(reason) || /^provider_(connection_|capability_|credential)/.test(reason);
}

// What the reporter is told about their case. Handler-only detail (notes,
// assignee, regression) never reaches this view.
export function feedbackCaseLabel(status: FeedbackCaseReporterView["status"]): string {
  switch (status) {
    case "open":
      return "已受理";
    case "resolved":
      return "已解决";
    case "dismissed":
      return "已关闭";
    default:
      return "处理中";
  }
}

function FeedbackCaseStatus({ feedbackCase }: { feedbackCase: FeedbackCaseReporterView }) {
  const label = feedbackCaseLabel(feedbackCase.status);
  const tone = feedbackCase.status === "resolved" ? "text-emerald-800 bg-emerald-50" : feedbackCase.status === "dismissed" ? "text-slate-700 bg-slate-100" : "text-amber-900 bg-amber-50";
  return (
    <div role="status" aria-label={`反馈处理状态：${label}`} className="mt-2 space-y-1 text-xs">
      <span className={`inline-flex items-center rounded px-2 py-0.5 font-medium ${tone}`}>反馈{label}</span>
      {feedbackCase.user_visible_reply ? <p className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 leading-5 text-slate-800">维护人员回复：{feedbackCase.user_visible_reply}</p> : null}
    </div>
  );
}

export function feedbackModeForMessage(message: Pick<Message, "verification_status" | "verification_reason"> & Partial<Pick<Message, "content">>): FeedbackMode {
  const reason = message.verification_reason ?? "";
  if (reason === "generation_cancelled") return "none";
  if (message.content && REFUSAL_NOTICES.has(message.content.trim())) return "report";
  if (message.verification_status === "unsupported") return "report";
  // Same precedence as backend allowed_feedback_kinds: a partial status is a
  // delivered partial answer even though its reason is coverage_incomplete.
  if (message.verification_status === "partial") return "both";
  if (UNRESOLVED_REASONS.has(reason)) return "report";
  return "rate";
}

function isSameCitation(a: Citation | null | undefined, b: Citation | null | undefined): boolean {
  if (!a || !b) return false;
  if (a.id && b.id) return a.id === b.id;
  return a.chunk_id === b.chunk_id && a.document_id === b.document_id;
}

async function copyToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to execCommand fallback below.
  }
  if (typeof document === "undefined") return false;
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.select();
  try {
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    document.body.removeChild(textarea);
  }
}

function useCopyAction() {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | null>(null);
  useEffect(() => () => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
  }, []);
  const copy = async (text: string) => {
    const ok = await copyToClipboard(text);
    if (!ok) return;
    setCopied(true);
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setCopied(false), 1600);
  };
  return { copied, copy };
}

function CodeBlock({ raw }: { raw: string }) {
  const { copied, copy } = useCopyAction();
  return (
    <div className="group/code relative">
      <pre className="overflow-x-auto rounded-lg border border-slate-200 bg-slate-50 p-3 pr-16 text-xs leading-6 text-slate-800">
        <code>{raw}</code>
      </pre>
      <button
        type="button"
        onClick={() => void copy(raw)}
        aria-label={copied ? "已复制代码" : "复制代码"}
        className={`absolute right-2 top-2 inline-flex h-7 items-center gap-1 rounded-md border px-2 text-xs font-medium transition-[background-color,border-color,color] duration-150 ${
          copied
            ? "border-emerald-200 bg-emerald-50 text-emerald-700"
            : "border-slate-200 bg-white/95 text-slate-600 hover:border-slate-300 hover:text-slate-950"
        }`}
      >
        <Icon name={copied ? "check" : "copy"} size="xs" />
        <span>{copied ? "已复制" : "复制"}</span>
      </button>
    </div>
  );
}

function InlineContent({
  value,
  citations,
  activeCitation,
  onCitation,
}: {
  value: string;
  citations: Citation[];
  activeCitation?: Citation | null;
  onCitation: (citation: Citation) => void;
}) {
  return <>{formatInline(value, citations, onCitation, "inline", activeCitation)}</>;
}

const inlineToken = /(\[\d+\]|`[^`\n]+`|\*\*[^*\n]+?\*\*|\*(?:[^\s*]|[^\s*][^*\n]*?[^\s*])\*|\[[^\]\n]+\]\((?:https?:\/\/|\/)[^\s)]+\))/g;

function formatInline(
  value: string,
  citations: Citation[],
  onCitation: (citation: Citation) => void,
  keyPrefix = "inline",
  activeCitation?: Citation | null,
): ReactNode[] {
  return value.split(inlineToken).map((part, index) => {
    const key = `${keyPrefix}-${index}`;
    const citationMatch = /^\[(\d+)\]$/.exec(part);
    const citation = citationMatch ? citations.find((item, position) =>
      item.order_verified !== false && (item.citation_index ?? position + 1) === Number(citationMatch[1]),
    ) : undefined;
    if (citation && citationMatch) {
      const active = isSameCitation(citation, activeCitation);
      return (
        <button
          key={key}
          type="button"
          onClick={() => onCitation(citation)}
          aria-pressed={active || undefined}
          className={`mx-0.5 inline rounded px-1 text-xs font-medium transition-colors duration-150 focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-600 ${
            active
              ? "bg-brand-600 text-white hover:bg-brand-700"
              : "bg-brand-50 text-brand-700 hover:bg-brand-100"
          }`}
          aria-label={`查看引用 ${citationMatch[1]}`}
          title={`查看来源 ${citationMatch[1]}`}
        >{part}</button>
      );
    }

    const linkMatch = /^\[([^\]\n]+)\]\(((?:https?:\/\/|\/)[^\s)]+)\)$/.exec(part);
    if (linkMatch) {
      const external = linkMatch[2].startsWith("http");
      return (
        <a
          key={key}
          href={linkMatch[2]}
          target={external ? "_blank" : undefined}
          rel={external ? "noopener noreferrer" : undefined}
          className="text-brand-700 underline decoration-brand-300 underline-offset-2 [overflow-wrap:anywhere] hover:text-brand-800"
        >
          {formatInline(linkMatch[1], citations, onCitation, key, activeCitation)}
        </a>
      );
    }

    const codeMatch = /^`([^`\n]+)`$/.exec(part);
    if (codeMatch) {
      return <code key={key} className="rounded bg-slate-100 px-1 py-0.5 font-mono text-[0.8125rem] text-slate-900 [overflow-wrap:anywhere]">{codeMatch[1]}</code>;
    }

    const strongMatch = /^\*\*([^*\n]+)\*\*$/.exec(part);
    if (strongMatch) {
      return <strong key={key} className="font-semibold text-slate-950">{formatInline(strongMatch[1], citations, onCitation, key, activeCitation)}</strong>;
    }

    const italicMatch = /^\*([^*\n]+)\*$/.exec(part);
    if (italicMatch) {
      return <em key={key} className="italic text-slate-900">{formatInline(italicMatch[1], citations, onCitation, key, activeCitation)}</em>;
    }

    return <span key={key}>{part}</span>;
  });
}

function tableCells(line: string): string[] {
  const trimmed = line.trim();
  if (!trimmed.includes("|")) return [];
  const cells = trimmed.split(/(?<!\\)\|/);
  if (cells[0] === "") cells.shift();
  if (cells[cells.length - 1] === "") cells.pop();
  return cells.map((cell) => cell.trim().replace(/\\\|/g, "|"));
}

function FormattedAnswer({
  content,
  citations,
  activeCitation,
  onCitation,
}: {
  content: string;
  citations: Citation[];
  activeCitation?: Citation | null;
  onCitation: (citation: Citation) => void;
}) {
  const blocks = content.split(/(```[\s\S]*?```)/g).filter(Boolean);
  return (
    <div className="min-w-0 space-y-3 text-sm leading-7 text-slate-800 [overflow-wrap:anywhere]">
      {blocks.map((block, blockIndex) => {
        if (block.startsWith("```")) {
          const raw = block.replace(/^```[^\n]*\n?/, "").replace(/```$/, "");
          return <CodeBlock key={blockIndex} raw={raw} />;
        }
        const lines = block.split("\n");
        const rendered: ReactNode[] = [];
        for (let lineIndex = 0; lineIndex < lines.length; lineIndex += 1) {
          const trimmed = lines[lineIndex].trim();
          if (!trimmed) continue;
          const header = tableCells(trimmed);
          const separator = tableCells(lines[lineIndex + 1] ?? "");
          if (header.length >= 2 && separator.length === header.length
            && separator.every((cell) => /^:?-{3,}:?$/.test(cell))) {
            const rows: string[][] = [];
            let next = lineIndex + 2;
            while (next < lines.length) {
              const row = tableCells(lines[next]);
              if (row.length !== header.length) break;
              rows.push(row);
              next += 1;
            }
            rendered.push(
              <div key={lineIndex} role="region" aria-label="回答表格，可横向滚动" tabIndex={0} className="max-w-full overflow-x-auto rounded-lg border border-slate-200">
                <table aria-label="回答中的表格" className="w-full min-w-[28rem] border-collapse text-left text-sm">
                  <thead className="border-b border-slate-200 bg-slate-50">
                    <tr>{header.map((cell, index) => <th key={index} scope="col" className="px-3 py-2 font-medium text-slate-950"><InlineContent value={cell} citations={citations} activeCitation={activeCitation} onCitation={onCitation} /></th>)}</tr>
                  </thead>
                  <tbody>{rows.map((row, rowIndex) => <tr key={rowIndex} className="border-b border-slate-200 last:border-b-0">{row.map((cell, cellIndex) => <td key={cellIndex} className="px-3 py-2 align-top"><InlineContent value={cell} citations={citations} activeCitation={activeCitation} onCitation={onCitation} /></td>)}</tr>)}</tbody>
                </table>
              </div>,
            );
            lineIndex = next - 1;
            continue;
          }

          const headingMatch = /^(#{1,4})\s+(.+)$/.exec(trimmed);
          if (headingMatch) {
            const level = headingMatch[1].length;
            const headingText = headingMatch[2];
            const headingClass = level <= 2
              ? "pt-2 text-base font-semibold leading-6 text-slate-950"
              : "pt-1.5 text-sm font-semibold leading-6 text-slate-950";
            if (level <= 2) {
              rendered.push(<h3 key={lineIndex} className={headingClass}><InlineContent value={headingText} citations={citations} activeCitation={activeCitation} onCitation={onCitation} /></h3>);
            } else {
              rendered.push(<h4 key={lineIndex} className={headingClass}><InlineContent value={headingText} citations={citations} activeCitation={activeCitation} onCitation={onCitation} /></h4>);
            }
            continue;
          }

          if (/^>\s?/.test(trimmed)) {
            const quoteLines: string[] = [];
            let next = lineIndex;
            while (next < lines.length && /^>\s?/.test(lines[next].trim())) {
              quoteLines.push(lines[next].trim().replace(/^>\s?/, ""));
              next += 1;
            }
            rendered.push(
              <blockquote key={lineIndex} className="space-y-1 border-l-2 border-slate-300 pl-3.5 text-slate-600">
                {quoteLines.map((quoteLine, qIdx) => (
                  <p key={qIdx}><InlineContent value={quoteLine} citations={citations} activeCitation={activeCitation} onCitation={onCitation} /></p>
                ))}
              </blockquote>,
            );
            lineIndex = next - 1;
            continue;
          }

          if (/^[-*]\s+/.test(trimmed)) {
            const items: string[] = [];
            let next = lineIndex;
            while (next < lines.length && /^[-*]\s+/.test(lines[next].trim())) {
              items.push(lines[next].trim().replace(/^[-*]\s+/, ""));
              next += 1;
            }
            rendered.push(
              <ul key={lineIndex} className="list-disc space-y-1.5 pl-5 marker:text-slate-400">
                {items.map((item, itemIdx) => (
                  <li key={itemIdx}><InlineContent value={item} citations={citations} activeCitation={activeCitation} onCitation={onCitation} /></li>
                ))}
              </ul>,
            );
            lineIndex = next - 1;
            continue;
          }

          if (/^\d+\.\s+/.test(trimmed)) {
            const items: string[] = [];
            let next = lineIndex;
            while (next < lines.length && /^\d+\.\s+/.test(lines[next].trim())) {
              items.push(lines[next].trim().replace(/^\d+\.\s+/, ""));
              next += 1;
            }
            rendered.push(
              <ol key={lineIndex} className="list-decimal space-y-1.5 pl-5 marker:font-medium marker:text-slate-500">
                {items.map((item, itemIdx) => (
                  <li key={itemIdx}><InlineContent value={item} citations={citations} activeCitation={activeCitation} onCitation={onCitation} /></li>
                ))}
              </ol>,
            );
            lineIndex = next - 1;
            continue;
          }

          rendered.push(<p key={lineIndex}><InlineContent value={trimmed} citations={citations} activeCitation={activeCitation} onCitation={onCitation} /></p>);
        }
        return <div key={blockIndex} className="space-y-2">{rendered}</div>;
      })}
    </div>
  );
}

const historyLink = / \[查看原会话\]\((\/\?conversation=[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\)(?=\n|$)/gi;

function PersonalHistoryAnswer({ content }: { content: string }) {
  const parts: ReactNode[] = [];
  let offset = 0;
  for (const match of content.matchAll(historyLink)) {
    parts.push(content.slice(offset, match.index));
    parts.push(
      <Link key={match.index} href={match[1]} prefetch={false} className="ml-1 text-brand-700 underline">查看原会话</Link>,
    );
    offset = match.index + match[0].length;
  }
  parts.push(content.slice(offset));
  return <div className="whitespace-pre-wrap break-words text-sm leading-7 text-slate-800">{parts}</div>;
}

function useFeedbackSubmit(onSubmit: (feedback: MessageFeedback) => Promise<void>) {
  const [state, setState] = useState<FeedbackState>("idle");
  const submit = async (feedback: MessageFeedback) => {
    setState("saving");
    try {
      await onSubmit(feedback);
      setState("saved");
    } catch {
      setState("error");
    }
  };
  return { state, submit, locked: state === "saving" || state === "saved" };
}

function FeedbackStatus({ state, savedLabel }: { state: FeedbackState; savedLabel: string }) {
  if (state === "saved") return <span className="ml-1 text-xs text-emerald-700">{savedLabel}</span>;
  if (state === "error") return <span className="ml-1 text-xs text-red-700">提交失败</span>;
  return null;
}

function FeedbackControls({
  onSubmit,
  compact = false,
  children,
}: {
  onSubmit: (feedback: MessageFeedback) => Promise<void>;
  compact?: boolean;
  children?: ReactNode;
}) {
  const { state, submit, locked } = useFeedbackSubmit(onSubmit);
  const [submittedRating, setSubmittedRating] = useState<"useful" | "not_useful" | null>(null);
  const handleRate = async (feedback: Extract<MessageFeedback, { rating: "useful" | "not_useful" }>) => {
    setSubmittedRating(feedback.rating);
    await submit(feedback);
  };
  return (
    <div className={compact ? "flex flex-wrap items-center gap-1" : "mt-3 flex flex-wrap items-center gap-1 border-t border-slate-100 pt-2"}>
      <IconButton
        label="有帮助"
        icon="thumb-up"
        disabled={locked}
        onClick={() => void handleRate({ rating: "useful" })}
        className={state === "saved" && submittedRating === "useful" ? "text-emerald-700" : ""}
      />
      <DropdownMenu
        ariaLabel="没解决原因"
        align="start"
        className="w-40"
        trigger={
          <IconButton
            label="没解决"
            icon="thumb-down"
            disabled={locked}
            className={state === "saved" && submittedRating === "not_useful" ? "text-amber-700" : ""}
          />
        }
      >
        {["未找到资料", "答案不准确", "引用不匹配", "答案太笼统"].map((reason) => (
          <button key={reason} type="button" role="menuitem" className={dropdownItemClassName} onClick={() => void handleRate({ rating: "not_useful", comment: reason })}>{reason}</button>
        ))}
      </DropdownMenu>
      <FeedbackStatus state={state} savedLabel="已记录" />
      {children}
    </div>
  );
}

function IssueReportControls({
  caseOpened,
  systemFailure,
  inline = false,
  compact = false,
  onSubmit,
}: {
  caseOpened: boolean;
  systemFailure: boolean;
  inline?: boolean;
  compact?: boolean;
  onSubmit: (feedback: MessageFeedback) => Promise<void>;
}) {
  const { state, submit, locked } = useFeedbackSubmit(onSubmit);
  const options = systemFailure ? SYSTEM_FAILURE_REPORTS : KNOWLEDGE_GAP_REPORTS;
  const containerClass = inline
    ? "ml-2 flex items-center gap-2"
    : compact
      ? "flex items-center gap-2"
      : "mt-3 flex items-center gap-2 border-t border-slate-200 pt-2";
  return (
    <div className={containerClass}>
      <DropdownMenu
        ariaLabel="报告问题原因"
        align="start"
        className="w-56"
        trigger={<button type="button" disabled={locked} className="min-h-8 rounded-lg border border-slate-300 px-2.5 text-xs font-medium text-slate-800 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50">报告未解决的问题</button>}
      >
        {options.map((option) => (
          <button key={option.reason} type="button" role="menuitem" className={dropdownItemClassName} onClick={() => void submit({ kind: "issue_report", reason: option.reason, comment: option.label })}>{option.label}</button>
        ))}
      </DropdownMenu>
      <FeedbackStatus state={state} savedLabel={caseOpened ? "已报告，维护人员会跟进" : "已记录本次体验反馈"} />
    </div>
  );
}

// U-02: say what the saved verification actually established, and flag
// sources that changed since the answer (new version, deleted, rule lapsed).
function VerificationNote({ message, citations }: { message: Message; citations: Citation[] }) {
  const note = verificationNote(message);
  const recheck = citations.some(citationNeedsRecheck);
  const conflicting = conflictingCitationFiles(citations);
  if (!note && !recheck && !conflicting.length) return null;
  return (
    <div className="min-w-0 space-y-1 text-xs leading-5">
      {note ? (
        <p aria-label="核验说明" className="text-slate-500">
          {note}
        </p>
      ) : null}
      {recheck ? <p role="note" className="text-amber-900">部分来源在回答之后已更新、删除或不再适用，请点开来源核对。</p> : null}
      {conflicting.length ? <p role="note" aria-label="来源可能冲突" className="text-amber-900">{conflicting.map((name) => `《${name}》`).join("")}文件名相近，可能是同一事项的不同版本，且没有设置替代关系；回答可能同时用到了两者，内容不一致时请核对各自的适用范围，或请知识库负责人设置替代关系。</p> : null}
    </div>
  );
}

function uniqueSourceCitations(citations: Citation[]): Citation[] {
  const seen = new Set<string>();
  const unique: Citation[] = [];
  for (const citation of citations) {
    const key = citation.filename ? `${citation.document_id}:${citation.filename}` : citation.document_id;
    if (!key || seen.has(key)) continue;
    seen.add(key);
    unique.push(citation);
  }
  return unique;
}

export function AssistantMessage({
  message,
  justArrived = false,
  activeCitation = null,
  showAdminTrace = false,
  onCitation,
  onOpenTrace,
  onFeedback,
}: {
  message: Message;
  justArrived?: boolean;
  activeCitation?: Citation | null;
  showAdminTrace?: boolean;
  onCitation: (citation: Citation, allCitations?: Citation[]) => void;
  onOpenTrace?: (message: Message) => void;
  onFeedback?: (messageId: string, feedback: MessageFeedback) => Promise<boolean | void>;
}) {
  // Refusals and failure notices carry no deliverable answer, so their
  // citations stay hidden; they can still be reported as unresolved (O-01).
  // A partial answer (R-05) keeps its verified citations and takes both.
  const { copied: answerCopied, copy: copyAnswer } = useCopyAction();
  const feedbackMode = feedbackModeForMessage(message);
  const visibleCitations = feedbackMode === "rate" || feedbackMode === "both" ? message.citations : [];
  const sourceSummaries = uniqueSourceCitations(visibleCitations);
  const openWithAll = (citation: Citation) => (
    visibleCitations.length > 1 ? onCitation(citation, visibleCitations) : onCitation(citation)
  );
  const [caseOpened, setCaseOpened] = useState(false);
  const submit = onFeedback ? async (feedback: MessageFeedback) => {
    const opened = await onFeedback(message.id, feedback);
    setCaseOpened(opened === true);
  } : null;
  const canCopyAnswer = Boolean(message.content.trim()) && feedbackMode !== "none";
  const canInspectTrace = Boolean(showAdminTrace && onOpenTrace);
  const hasVerification = Boolean(
    verificationNote(message)
    || visibleCitations.some(citationNeedsRecheck)
    || conflictingCitationFiles(visibleCitations).length,
  );
  const hasFooterControls = Boolean(canCopyAnswer || canInspectTrace || (submit && feedbackMode !== "none"));
  const hasMetaSection = visibleCitations.length > 0 || hasVerification || hasFooterControls || Boolean(message.feedback_case);
  return (
    <article id={`message-${message.id}`} className="min-w-0 w-full max-w-[820px] py-1">
      <div className={justArrived ? "answer-reveal-body" : undefined}>
        {feedbackMode === "both" ? (
          <p role="note" className="mb-2.5 border-l-2 border-amber-500 pl-2.5 text-xs leading-5 text-amber-900">
            部分回答：仅保留有依据的内容，缺口已在文末说明
          </p>
        ) : null}
        {message.verification_reason === "personal_history_lookup"
          ? <PersonalHistoryAnswer content={message.content} />
          : <FormattedAnswer content={message.content} citations={visibleCitations} activeCitation={activeCitation} onCitation={openWithAll} />}
      </div>
      {hasMetaSection ? (
        <div className={justArrived ? "answer-reveal-meta" : undefined}>
          {visibleCitations.length ? (
            <div className="mt-3 flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-t border-slate-200/80 pt-2.5 text-xs">
              <div className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1 text-slate-600">
                {visibleCitations.some(item => item.order_verified === false) && <span className="text-amber-800">历史引用顺序无法确认，请逐一核对来源。</span>}
                <span className="text-slate-500">来源：</span>
                {sourceSummaries.slice(0, 3).map((item, index) => {
                  const activeSource = Boolean(
                    activeCitation
                    && activeCitation.document_id === item.document_id
                    && (!item.filename || activeCitation.filename === item.filename),
                  );
                  return (
                    <span
                      key={item.filename ? `${item.document_id}:${item.filename}` : item.document_id}
                      className="inline-flex min-w-0 items-center gap-1.5"
                    >
                      {index > 0 ? <span aria-hidden="true" className="text-slate-300">·</span> : null}
                      <button
                        type="button"
                        onClick={() => openWithAll(item)}
                        aria-current={activeSource ? "true" : undefined}
                        className={`max-w-[16rem] truncate text-left transition-colors duration-150 ${
                          activeSource
                            ? "font-medium text-brand-700 underline underline-offset-2"
                            : "text-slate-700 hover:text-brand-700"
                        }`}
                        title={item.filename}
                      >
                        {item.filename}
                      </button>
                    </span>
                  );
                })}
                {sourceSummaries.length > 3 ? <span className="text-slate-400">等 {sourceSummaries.length} 篇</span> : null}
              </div>
              <button
                type="button"
                onClick={() => openWithAll(visibleCitations[0])}
                className="shrink-0 font-medium text-brand-700 transition-colors duration-150 hover:text-brand-800"
              >
                查看 {visibleCitations.length} 个来源
              </button>
            </div>
          ) : null}
          {hasVerification || hasFooterControls ? (
            <div className={`${visibleCitations.length ? "mt-1.5" : "mt-3 border-t border-slate-200/80 pt-2"} flex flex-wrap items-center justify-between gap-x-4 gap-y-1.5`}>
              {hasVerification ? <VerificationNote message={message} citations={visibleCitations} /> : <span />}
              <div className="flex flex-wrap items-center gap-1">
                {canInspectTrace ? (
                  <button
                    type="button"
                    onClick={() => onOpenTrace?.(message)}
                    className="inline-flex min-h-8 items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50/70 px-2.5 text-xs font-medium text-slate-600 transition-colors hover:border-slate-300 hover:bg-slate-100 hover:text-slate-950"
                  >
                    <Icon name="activity" size="xs" />
                    <span>执行链路</span>
                    {message.latency_ms > 0 ? (
                      <span className="font-mono text-[11px] tabular-nums text-slate-500">
                        {formatDurationMs(message.latency_ms)}
                      </span>
                    ) : null}
                  </button>
                ) : null}
                {canCopyAnswer ? (
                  <IconButton
                    label={answerCopied ? "已复制回答" : "复制回答"}
                    icon={answerCopied ? "check" : "copy"}
                    onClick={() => void copyAnswer(message.content)}
                    className={answerCopied ? "text-emerald-700" : ""}
                  />
                ) : null}
                {submit && feedbackMode === "rate" ? <FeedbackControls compact onSubmit={submit} /> : null}
                {submit && feedbackMode === "both" ? (
                  <FeedbackControls compact onSubmit={submit}>
                    <IssueReportControls caseOpened={caseOpened} inline systemFailure={false} onSubmit={submit} />
                  </FeedbackControls>
                ) : null}
                {submit && feedbackMode === "report" ? (
                  <IssueReportControls caseOpened={caseOpened} compact systemFailure={isSystemFailureReason(message.verification_reason ?? "")} onSubmit={submit} />
                ) : null}
              </div>
            </div>
          ) : null}
          {message.feedback_case ? <FeedbackCaseStatus feedbackCase={message.feedback_case} /> : null}
        </div>
      ) : null}
    </article>
  );
}
