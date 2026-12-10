import type { AssistantHandling, AssistantTurnEvent } from "../types";
import {
  ApiError,
  apiGet,
  apiPost,
  createIdempotencyKey,
  requestStream,
  streamJsonEvents,
} from "../transport";
import { ChatStreamResumeUnavailableError } from "./chat";

const MAX_STREAM_RECONNECTS = 2;
const STREAM_RECONNECT_DELAY_MS = 250;

function abortReason(signal?: AbortSignal): unknown {
  if (signal?.reason !== undefined) return signal.reason;
  return new DOMException("请求已取消", "AbortError");
}

function waitForReconnect(delayMs: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) return Promise.reject(abortReason(signal));
  return new Promise((resolve, reject) => {
    const timeout = window.setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, delayMs);
    const onAbort = () => {
      window.clearTimeout(timeout);
      reject(abortReason(signal));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function normalizeEventIdentity(event: AssistantTurnEvent): AssistantTurnEvent {
  if (!event.event_id || (event.turn_id && event.sequence !== undefined)) return event;
  const separator = event.event_id.lastIndexOf(":");
  if (separator <= 0) return event;
  const sequence = Number(event.event_id.slice(separator + 1));
  if (!Number.isInteger(sequence)) return event;
  return {
    ...event,
    turn_id: event.turn_id ?? event.event_id.slice(0, separator),
    sequence: event.sequence ?? sequence,
  };
}

function eventDeduplicationKey(event: AssistantTurnEvent): string | null {
  if (
    typeof event.turn_id !== "string"
    || typeof event.sequence !== "number"
    || !Number.isInteger(event.sequence)
  ) return null;
  return `${event.turn_id}:${event.sequence}`;
}

function resumeUnavailable(error: unknown): ChatStreamResumeUnavailableError | null {
  if (error instanceof ChatStreamResumeUnavailableError) return error;
  if (error instanceof ApiError && error.code === "stream_resume_unavailable") {
    return new ChatStreamResumeUnavailableError(error.message);
  }
  return null;
}

function isTerminalEvent(event: AssistantTurnEvent): boolean {
  return event.type === "done"
    || event.type === "error"
    || event.type === "clarification_required"
    || event.type === "clarification_cancelled"
    || event.type === "scope_required"
    || event.type === "permission_denied"
    || event.type === "user_budget_exhausted"
    || event.type === "user_budget_overdraft_exhausted";
}

export const getAssistantConfig = (token: string, signal?: AbortSignal) =>
  apiGet<{ assistant_entry_mode: "auto" | "explicit" }>("/assistant/config", token, signal);

export async function cancelAssistantTurn(
  token: string,
  turnId: string,
): Promise<{ turn_id: string; status: "cancel_requested" | "cancelled" | "completed" | "failed" }> {
  return apiPost<{ turn_id: string; status: "cancel_requested" | "cancelled" | "completed" | "failed" }>(
    `/assistant/turns/${encodeURIComponent(turnId)}/cancel`,
    {},
    token,
  );
}

export async function streamAssistantTurn(
  token: string,
  workspaceId: string,
  payload: {
    input: string;
    handling: AssistantHandling;
    conversation_id?: string | null;
    knowledge_base_ids?: string[];
    task_knowledge_base_id?: string;
    resolved_ticket_key?: string;
  },
  onEvent: (event: AssistantTurnEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const path = `/workspaces/${workspaceId}/assistant/turns`;
  const idempotencyKey = createIdempotencyKey();
  const seenEvents = new Set<string>();
  let activeTurnId: string | undefined;
  let lastEventId: string | undefined;
  let reconnects = 0;
  let dispatchedAnyEvent = false;

  while (true) {
    if (signal?.aborted) throw abortReason(signal);

    let response: Response;
    try {
      response = await requestStream(path, payload, {
        token,
        signal,
        errorMessage: "助手处理失败",
        lastEventId,
        idempotencyKey,
      });
    } catch (error) {
      if (signal?.aborted) throw abortReason(signal);
      const resumeError = resumeUnavailable(error);
      if (resumeError) throw resumeError;
      if (error instanceof ApiError || error instanceof SyntaxError) throw error;
      if (reconnects >= MAX_STREAM_RECONNECTS || (dispatchedAnyEvent && !lastEventId)) {
        throw error;
      }
      reconnects += 1;
      await waitForReconnect(
        STREAM_RECONNECT_DELAY_MS * (2 ** (reconnects - 1)),
        signal,
      );
      continue;
    }

    let terminal = false;
    let streamFailure: unknown;
    const isResume = reconnects > 0;

    try {
      for await (const rawEvent of streamJsonEvents<AssistantTurnEvent>(response)) {
        const event = normalizeEventIdentity(rawEvent);
        if (isResume && activeTurnId && event.turn_id !== activeTurnId) {
          throw new ChatStreamResumeUnavailableError(
            "服务端未恢复原有助手流，请查询本轮最终状态。",
          );
        }

        const deduplicationKey = eventDeduplicationKey(event);
        if (deduplicationKey && seenEvents.has(deduplicationKey)) continue;
        if (deduplicationKey) seenEvents.add(deduplicationKey);
        if (!activeTurnId && event.turn_id) activeTurnId = event.turn_id;
        if (event.event_id) lastEventId = event.event_id;
        dispatchedAnyEvent = true;

        onEvent(event);
        if (event.type === "error" && event.code === "stream_resume_unavailable") {
          throw new ChatStreamResumeUnavailableError(event.message);
        }
        if (isTerminalEvent(event)) terminal = true;
      }
    } catch (error) {
      streamFailure = error;
    }

    if (terminal) return;
    if (signal?.aborted) throw abortReason(signal);
    const resumeError = resumeUnavailable(streamFailure);
    if (resumeError) throw resumeError;
    if (streamFailure instanceof SyntaxError) throw streamFailure;
    if (reconnects >= MAX_STREAM_RECONNECTS || (dispatchedAnyEvent && !lastEventId)) {
      if (streamFailure) throw streamFailure;
      throw new Error("助手流式响应未返回终态事件");
    }

    reconnects += 1;
    await waitForReconnect(
      STREAM_RECONNECT_DELAY_MS * (2 ** (reconnects - 1)),
      signal,
    );
  }
}
