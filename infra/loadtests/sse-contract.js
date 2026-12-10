// Pure SSE validation shared by k6 and node tests. These are fresh requests,
// not resumed streams: RAG sequence starts at 1; Agent has no SSE sequence/id.
// Contracts: chat_event_buffer._append, ChatTurnCoordinator._stream_rag_events,
// start_agent_run/_continue_run. A refusal is a delivery; a provider fallback
// with verification_reason=generation_failed is not.

export const failureReasons = [
  "timeout", "transport_error", "permission_denied", "budget_rejected",
  "rate_limited", "infrastructure_error", "http_error", "invalid_response",
  "invalid_sse", "missing_done", "identity_mismatch", "sequence_mismatch",
  "unexpected_event", "terminal_failure", "stream_error", "unexpected_write_plan",
];

export function classifyError(code, status = 0) {
  const value = typeof code === "string" ? code : "";
  if (/timeout|timed_out/.test(value)) return "timeout";
  if (/budget|quota|call_limit_reached/.test(value)) return "budget_rejected";
  if (status === 401 || status === 403 || /permission|access_denied|forbidden/.test(value)) {
    return "permission_denied";
  }
  if (status === 429) return "rate_limited";
  if (status >= 500 || /generation_failed|verifier_unavailable|provider|pricing|lease|execution_failed|tool_failed/.test(value)) {
    return "infrastructure_error";
  }
  return status ? "http_error" : "stream_error";
}

export function httpFailure(response) {
  if (Number(response.error_code) === 1050 || /timeout/i.test(response.error || "")) return "timeout";
  const status = Number(response.status) || 0;
  let code = "";
  try {
    const payload = JSON.parse(response.body || "{}");
    code = payload.code || (typeof payload.detail === "string" ? payload.detail : payload.detail?.code);
  } catch (_) { /* A proxy can return non-JSON; status remains useful. */ }
  // k6 assigns error_code to HTTP errors too (403 -> 1403, 500 -> 1500).
  // An available error response takes precedence over that generic field.
  // A timeout, failed connection, or interrupted HTTP-200 body is still a
  // transport failure, even if the buffered body contains a valid done event.
  if (status >= 300) return classifyError(code, status);
  if (Number(response.error_code) > 0 || status === 0) return "transport_error";
  return classifyError(code, status);
}

export function parseSse(body) {
  if (typeof body !== "string") return { frames: [], error: "invalid_sse" };
  const blocks = body.replace(/\r\n?/g, "\n").split("\n\n");
  const tail = blocks.pop();
  const frames = [];
  let error = tail.split("\n").some((line) => line && !line.startsWith(":"))
    ? "invalid_sse" : null;
  for (const block of blocks) {
    const data = [];
    let id = null;
    for (const line of block.split("\n")) {
      if (!line || line.startsWith(":")) continue;
      const colon = line.indexOf(":");
      const field = colon < 0 ? line : line.slice(0, colon);
      let value = colon < 0 ? "" : line.slice(colon + 1);
      if (value.startsWith(" ")) value = value.slice(1);
      if (field === "data") data.push(value);
      if (field === "id") id = value;
    }
    if (!data.length) continue;
    try {
      const event = JSON.parse(data.join("\n"));
      if (!event || Array.isArray(event) || typeof event !== "object" || typeof event.type !== "string") {
        throw new Error();
      }
      frames.push({ id, event });
    } catch (_) { error = "invalid_sse"; }
  }
  return { frames, error };
}

const present = (value) => typeof value === "string" && value.trim().length > 0;
const ragTypes = ["started", "phase", "delta", "verification", "correction_start", "error", "done"];
const agentTypes = ["budget_degraded", "run_started", "plan", "delta", "correction_start", "step_completed", "approval_required", "error", "done"];
const protocolFailures = ["invalid_sse", "missing_done", "identity_mismatch", "sequence_mismatch",
  "unexpected_event", "invalid_response", "unexpected_write_plan"];
const terminalModelFailures = ["generation_failed", "verifier_unavailable", "budget_exhausted",
  "workspace_budget_circuit", "call_limit_reached"];
const safeCode = (value) => typeof value === "string" && /^[A-Za-z0-9_-]{1,128}$/.test(value) ? value : null;

export function ragDeliveryOutcome(status, reason) {
  if (reason === "verifier_unavailable") return "verification_failure";
  if (reason === "generation_failed") return "generation_failure";
  if (["budget_exhausted", "workspace_budget_circuit", "call_limit_reached"].includes(reason)) return "budget_failure";
  if (["no_context", "no_relevant_context"].includes(reason) || status === "unsupported") return "refusal";
  return ["supported", "partial"].includes(status) ? "answer" : "unknown";
}

export function validateSse(body, kind, expected = {}) {
  if (kind !== "rag" && kind !== "agent") throw new Error("Unknown stream kind");
  const parsed = parseSse(body);
  let reason = parsed.error;
  let started = false;
  let done = false;
  let identity = null;
  let conversationId = null;
  let userMessageId = null;
  let previousSequence = 0;
  let plan = null;
  let completedSteps = 0;
  let firstDelta = false;
  let firstProvisionalDelta = false;
  let deliveryOutcome = "unknown";
  let verificationStatus = null;
  let verificationReason = null;
  const reasons = parsed.error ? [parsed.error] : [];
  const codes = [];
  const reject = (value) => {
    reason = reason || value;
    if (!reasons.includes(value)) reasons.push(value);
  };
  const recordCode = (value) => {
    if (safeCode(value) && !codes.includes(value)) codes.push(value);
  };

  for (const { id, event } of parsed.frames) {
    if (done) reject("unexpected_event");
    if (kind === "rag") {
      if (!present(event.turn_id)) reject("identity_mismatch");
      if (identity === null) identity = event.turn_id;
      if (event.turn_id !== identity || (expected.turn_id && event.turn_id !== expected.turn_id)) {
        reject("identity_mismatch");
      }
      if (!Number.isInteger(event.sequence) || event.sequence !== previousSequence + 1) {
        reject("sequence_mismatch");
      }
      if (event.event_id !== `${event.turn_id}:${event.sequence}` || id !== event.event_id) {
        reject("identity_mismatch");
      }
      previousSequence = event.sequence;
      if (!ragTypes.includes(event.type)) reject("unexpected_event");
      if (event.type === "started") {
        if (started || previousSequence !== 1) reject("unexpected_event");
        started = true;
        conversationId = event.conversation_id;
        userMessageId = event.user_message_id;
        if (!present(conversationId) || !present(userMessageId)
          || (expected.conversation_id && conversationId !== expected.conversation_id)) {
          reject("identity_mismatch");
        }
      } else if (event.type !== "error" && !started) reject("unexpected_event");
      if (event.conversation_id !== undefined && event.conversation_id !== conversationId) {
        reject("identity_mismatch");
      }
      if (event.type === "delta") {
        if (typeof event.delta !== "string") reject("invalid_sse");
        firstDelta = firstDelta || Boolean(event.delta);
        firstProvisionalDelta = firstProvisionalDelta || (Boolean(event.delta) && event.provisional === true);
      }
      if (event.type === "done") {
        if (!present(event.message_id) || event.message_id === userMessageId
          || !present(event.conversation_id) || event.conversation_id !== conversationId) {
          reject("identity_mismatch");
        }
        verificationStatus = ["supported", "partial", "unsupported"].includes(event.verification_status) ? event.verification_status : null;
        verificationReason = safeCode(event.verification_reason);
        deliveryOutcome = ragDeliveryOutcome(verificationStatus, verificationReason);
        if (terminalModelFailures.includes(verificationReason)) {
          recordCode(verificationReason);
          reject(classifyError(verificationReason));
        }
        done = true;
      }
    } else {
      if (!agentTypes.includes(event.type)) reject("unexpected_event");
      if (event.type === "run_started") {
        if (started || !present(event.run_id)) reject("identity_mismatch");
        started = true;
        identity = event.run_id;
        if (event.status !== "running") reject("unexpected_event");
      } else if (!["budget_degraded", "error"].includes(event.type) && !started) {
        reject("unexpected_event");
      }
      if (event.run_id !== undefined && (event.run_id !== identity
        || (expected.run_id && event.run_id !== expected.run_id))) reject("identity_mismatch");
      if (event.type === "budget_degraded" && started) reject("unexpected_event");
      if (["delta", "correction_start"].includes(event.type)) {
        const planned = plan?.[completedSteps];
        if (!planned || planned.tool !== "search_knowledge" || event.step_id !== planned.id
          || event.run_id !== identity) reject("identity_mismatch");
        if (event.type === "delta") {
          if (typeof event.delta !== "string") reject("invalid_sse");
          firstDelta = firstDelta || Boolean(event.delta);
          firstProvisionalDelta = firstProvisionalDelta || (Boolean(event.delta) && event.provisional === true);
        }
      }
      if (event.type === "plan") {
        if (plan !== null || !Array.isArray(event.steps) || event.steps.length < 1) {
          reject("unexpected_event");
        } else {
          plan = event.steps;
          const ids = new Set();
          for (let i = 0; i < plan.length; i++) {
            const step = plan[i];
            if (!step || !present(step.id) || ids.has(step.id) || step.sequence !== i + 1) {
              reject("sequence_mismatch");
            }
            ids.add(step?.id);
            if (!["search_knowledge", "get_ticket"].includes(step?.tool)) reject("unexpected_write_plan");
          }
        }
      }
      if (event.type === "step_completed") {
        const planned = plan?.[completedSteps];
        const step = event.step;
        if (!planned || !step || step.sequence !== completedSteps + 1) reject("sequence_mismatch");
        else if (planned.id !== step.id || planned.tool !== step.tool) reject("identity_mismatch");
        if (step?.status !== "completed") reject("terminal_failure");
        completedSteps++;
      }
      if (event.type === "approval_required") reject("terminal_failure");
      if (event.type === "done") {
        if (!present(event.run_id) || event.run_id !== identity) reject("identity_mismatch");
        if (event.status !== "completed") reject("terminal_failure");
        if (!plan || completedSteps !== plan.length) reject("sequence_mismatch");
        deliveryOutcome = event.status === "completed" ? "agent_completed" : "agent_failure";
        done = true;
      }
    }
    if (event.type === "error") {
      recordCode(event.code);
      reject(classifyError(event.code));
    }
  }
  if (!done) reject("missing_done");
  return { ok: !reason, reason: reason || "ok", event_count: parsed.frames.length,
    done_seen: done, first_delta_seen: firstDelta, first_provisional_delta_seen: firstProvisionalDelta,
    protocol_complete: started && done && !reasons.some((value) => protocolFailures.includes(value)),
    delivery_outcome: deliveryOutcome, verification_status: verificationStatus,
    verification_reason: verificationReason, failure_reasons: reasons, failure_codes: codes, identity };
}

export function validateStreamResponse(response, kind, expected = {}) {
  if (response.status !== 200 || Number(response.error_code) > 0) {
    return { ok: false, reason: httpFailure(response) };
  }
  const headers = response.headers || {};
  const contentType = headers["Content-Type"] || headers["content-type"] || "";
  if (!contentType.toLowerCase().startsWith("text/event-stream")) {
    return { ok: false, reason: "invalid_response" };
  }
  return validateSse(response.body, kind, expected);
}

// GET /knowledge-bases/{kb_id}/documents returns list[DocumentOut], including
// an empty list. A proxy's HTTP-200 HTML page is not a successful API response.
export function validateDocumentListResponse(response) {
  if (response.status !== 200 || Number(response.error_code) > 0) {
    return { ok: false, reason: httpFailure(response) };
  }
  const headers = response.headers || {};
  const contentType = headers["Content-Type"] || headers["content-type"] || "";
  if (!/^application\/(?:[\w.-]+\+)?json(?:\s*;|$)/i.test(contentType.trim())) {
    return { ok: false, reason: "invalid_response" };
  }
  try {
    const documents = JSON.parse(response.body);
    if (!Array.isArray(documents) || documents.some((document) =>
      document === null || Array.isArray(document) || typeof document !== "object")) {
      return { ok: false, reason: "invalid_response" };
    }
    return { ok: true, reason: "ok" };
  } catch (_) {
    return { ok: false, reason: "invalid_response" };
  }
}
