import type {
  ChatCorrectionStartEvent,
  ChatDeltaEvent,
  ChatDoneEvent,
  ChatErrorEvent,
  ChatPhaseEvent,
  ChatStartedEvent,
  ChatStatusEvent,
  ChatVerificationEvent,
  CitationContext,
  Conversation,
  Feedback,
  FeedbackPayload,
  MessageTrace,
} from "../types";
import {
  ApiError,
  apiDelete,
  apiGet,
  apiPatch,
  apiPost,
  createIdempotencyKey,
  requestStream,
  streamJsonEvents,
} from "../transport";

const MAX_STREAM_RECONNECTS = 2;
const STREAM_RECONNECT_DELAY_MS = 250;

type ChatStreamEvent =
  | ChatDeltaEvent
  | ChatStartedEvent
  | ChatStatusEvent
  | ChatPhaseEvent
  | ChatVerificationEvent
  | ChatCorrectionStartEvent
  | ChatErrorEvent
  | ChatDoneEvent;

export class ChatStreamResumeUnavailableError extends Error {
  readonly code = "stream_resume_unavailable";

  constructor(message = "流式回答已断开且无法恢复，请查询本轮最终状态。") {
    super(message);
    this.name = "ChatStreamResumeUnavailableError";
  }
}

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

function eventDeduplicationKey(event: ChatStreamEvent): string | null {
  if (
    typeof event.turn_id !== "string"
    || typeof event.sequence !== "number"
    || !Number.isInteger(event.sequence)
  ) return null;
  return `${event.turn_id}:${event.sequence}`;
}

function normalizeEventIdentity(event: ChatStreamEvent): ChatStreamEvent {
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

function asResumeUnavailable(error: unknown): ChatStreamResumeUnavailableError | null {
  if (error instanceof ChatStreamResumeUnavailableError) return error;
  if (error instanceof ApiError && error.code === "stream_resume_unavailable") {
    return new ChatStreamResumeUnavailableError(error.message);
  }
  return null;
}

function terminalStreamError(event: ChatErrorEvent): Error & { code: string } {
  return Object.assign(new Error(event.message), { code: event.code });
}

/** U-02: the cited block with its section, for readers checking evidence. */
export async function getCitationContext(
  token: string,
  citationId: string,
  window = 2,
): Promise<CitationContext> {
  return apiGet<CitationContext>(`/citations/${citationId}/context?window=${window}`, token);
}

/** Platform admin only: structured turn execution trace (stage waterfall, invocations, failovers). */
export async function getMessageTrace(
  token: string,
  messageId: string,
  signal?: AbortSignal,
): Promise<MessageTrace> {
  return apiGet<MessageTrace>(`/messages/${messageId}/trace`, token, signal);
}

export async function getConversation(
  token: string,
  conversationId: string,
  signal?: AbortSignal,
): Promise<Conversation> {
  return apiGet<Conversation>(`/conversations/${conversationId}`, token, signal);
}

export async function listWorkspaceConversations(
  token: string,
  workspaceId: string,
  options: { q?: string; limit?: number; offset?: number } = {},
  signal?: AbortSignal,
): Promise<Conversation[]> {
  const params = new URLSearchParams();
  if (options.q) params.set("q", options.q);
  if (options.limit != null) params.set("limit", String(options.limit));
  if (options.offset != null) params.set("offset", String(options.offset));
  const query = params.toString();
  return apiGet<Conversation[]>(
    `/workspaces/${workspaceId}/conversations${query ? `?${query}` : ""}`,
    token,
    signal,
  );
}

export async function renameConversation(
  token: string,
  conversationId: string,
  title: string,
): Promise<Conversation> {
  return apiPatch<Conversation>(`/conversations/${conversationId}`, { title }, token);
}

export async function deleteConversation(token: string, conversationId: string): Promise<void> {
  return apiDelete(`/conversations/${conversationId}`, token);
}

export async function submitFeedback(
  token: string,
  payload: FeedbackPayload,
): Promise<Feedback> {
  return apiPost<Feedback>("/feedback", { comment: "", ...payload }, token);
}

export async function cancelChatTurn(
  token: string,
  turnId: string,
): Promise<{ turn_id: string; status: "cancel_requested" | "cancelled" | "completed" | "failed" }> {
  return apiPost<{ turn_id: string; status: "cancel_requested" | "cancelled" | "completed" | "failed" }>(
    `/chat/turns/${encodeURIComponent(turnId)}/cancel`,
    {},
    token,
  );
}

export async function streamChat(
  token: string,
  kbId: string,
  payload: { conversation_id?: string | null; question: string },
  onDelta: (delta: string) => void,
  onStatus?: (stage: ChatStatusEvent["stage"]) => void,
  onError?: (error: ChatErrorEvent) => void,
  signal?: AbortSignal,
  onStarted?: (event: ChatStartedEvent) => void,
  onCorrection?: (event: ChatCorrectionStartEvent) => void,
): Promise<ChatDoneEvent> {
  return streamChatEndpoint(
    `/knowledge-bases/${kbId}/chat`,
    token,
    payload,
    onDelta,
    onStatus,
    onError,
    signal,
    onStarted,
    onCorrection,
  );
}

export async function streamWorkspaceChat(
  token: string,
  workspaceId: string,
  payload: { conversation_id?: string | null; question: string; knowledge_base_ids?: string[] },
  onDelta: (delta: string) => void,
  onStatus?: (stage: ChatStatusEvent["stage"]) => void,
  onError?: (error: ChatErrorEvent) => void,
  signal?: AbortSignal,
  onStarted?: (event: ChatStartedEvent) => void,
  onCorrection?: (event: ChatCorrectionStartEvent) => void,
): Promise<ChatDoneEvent> {
  return streamChatEndpoint(
    `/workspaces/${workspaceId}/chat`,
    token,
    payload,
    onDelta,
    onStatus,
    onError,
    signal,
    onStarted,
    onCorrection,
  );
}

async function streamChatEndpoint(
  path: string,
  token: string,
  payload: { conversation_id?: string | null; question: string; knowledge_base_ids?: string[] },
  onDelta: (delta: string) => void,
  onStatus?: (stage: ChatStatusEvent["stage"]) => void,
  onError?: (error: ChatErrorEvent) => void,
  signal?: AbortSignal,
  onStarted?: (event: ChatStartedEvent) => void,
  onCorrection?: (event: ChatCorrectionStartEvent) => void,
): Promise<ChatDoneEvent> {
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
        errorMessage: "POST /chat 失败",
        lastEventId,
        idempotencyKey,
      });
    } catch (error) {
      if (signal?.aborted) throw abortReason(signal);
      const resumeError = asResumeUnavailable(error);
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

    let doneEvent: ChatDoneEvent | null = null;
    let lastServerError: ChatErrorEvent | null = null;
    let streamFailure: unknown;
    const isResume = reconnects > 0;

    try {
      for await (const rawEvent of streamJsonEvents<ChatStreamEvent>(response)) {
        const event = normalizeEventIdentity(rawEvent);
        if (
          isResume
          && activeTurnId
          && event.turn_id !== activeTurnId
        ) {
          throw new ChatStreamResumeUnavailableError(
            "服务端未恢复原有回答流，请查询本轮最终状态。",
          );
        }

        const deduplicationKey = eventDeduplicationKey(event);
        if (deduplicationKey && seenEvents.has(deduplicationKey)) continue;
        if (deduplicationKey) seenEvents.add(deduplicationKey);
        if (!activeTurnId && event.turn_id) activeTurnId = event.turn_id;
        if (event.event_id) lastEventId = event.event_id;
        dispatchedAnyEvent = true;

        if (event.type === "started") onStarted?.(event);
        else if (event.type === "delta") onDelta(event.delta);
        else if (event.type === "status" || event.type === "phase") onStatus?.(event.stage);
        else if (event.type === "correction_start") onCorrection?.(event);
        else if (event.type === "error") {
          onError?.(event);
          if (event.code === "stream_resume_unavailable") {
            throw new ChatStreamResumeUnavailableError(event.message);
          }
          lastServerError = event;
        } else if (event.type === "done") {
          doneEvent = event;
        }
      }
    } catch (error) {
      streamFailure = error;
    }

    if (doneEvent) return doneEvent;
    if (signal?.aborted) throw abortReason(signal);
    const resumeError = asResumeUnavailable(streamFailure);
    if (resumeError) throw resumeError;
    if (streamFailure instanceof SyntaxError) throw streamFailure;
    if (lastServerError) throw terminalStreamError(lastServerError);
    if (reconnects >= MAX_STREAM_RECONNECTS || (dispatchedAnyEvent && !lastEventId)) {
      if (streamFailure) throw streamFailure;
      throw new Error("流式响应未返回完成事件");
    }

    reconnects += 1;
    await waitForReconnect(
      STREAM_RECONNECT_DELAY_MS * (2 ** (reconnects - 1)),
      signal,
    );
  }
}
