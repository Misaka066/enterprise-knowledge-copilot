import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { httpFailure, parseSse, validateDocumentListResponse, validateSse, validateStreamResponse } from "./sse-contract.js";

// These synthetic wire fixtures also exercise the Python client. The CLI's
// dump mode uses only the standard library and performs no network/app imports.
const script = fileURLToPath(new URL("../../backend/scripts/measure_streams.py", import.meta.url));
const fixtures = JSON.parse(execFileSync(process.env.K6_TEST_PYTHON || "python3", [script, "--dump-fixtures"],
  { encoding: "utf8" }));
const success = (kind) => fixtures.find((item) => item.name === `${kind}_success`).body;
const encode = (frames) => frames.map(({ id, event }) =>
  `${id === null ? "" : `id: ${id}\n`}data: ${JSON.stringify(event)}\n\n`).join("");

for (const fixture of fixtures) {
  test(fixture.name, () => {
    const result = validateSse(fixture.body, fixture.kind);
    assert.equal(result.reason, fixture.reason);
    assert.equal(result.ok, fixture.reason === "ok");
  });
}

test("comments, CRLF and multiline data follow SSE framing", () => {
  const frames = parseSse(success("rag")).frames;
  const body = frames.map(({ id, event }) => `: keepalive\n\nid: ${id}\n` +
    JSON.stringify(event, null, 2).split("\n").map((line) => `data: ${line}\n`).join("") + "\n").join("");
  assert.equal(validateSse(body.replaceAll("\n", "\r\n"), "rag").ok, true);
});

test("HTTP 200 and data without a terminal are not success", () => {
  const frames = parseSse(success("rag")).frames;
  assert.equal(validateSse(encode(frames.slice(0, 3)), "rag").reason, "missing_done");
  assert.equal(validateSse(success("rag").trimEnd(), "rag").reason, "invalid_sse");
  assert.equal(validateSse("data: not-json\n\n", "rag").reason, "invalid_sse");
});

test("RAG terminal must match conversation, message and SSE id", () => {
  for (const field of ["conversation_id", "message_id"]) {
    const frames = parseSse(success("rag")).frames;
    frames.at(-1).event[field] = "";
    assert.equal(validateSse(encode(frames), "rag").reason, "identity_mismatch");
  }
  const frames = parseSse(success("rag")).frames;
  frames.at(-1).id = "wrong-frame-id";
  assert.equal(validateSse(encode(frames), "rag").reason, "identity_mismatch");
  assert.equal(validateSse(success("rag"), "rag", { conversation_id: "other" }).reason, "identity_mismatch");
});

test("RAG rejects out-of-order events and events after done", () => {
  const frames = parseSse(success("rag")).frames;
  [frames[1], frames[2]] = [frames[2], frames[1]];
  assert.equal(validateSse(encode(frames), "rag").reason, "sequence_mismatch");
  const valid = parseSse(success("rag")).frames;
  assert.equal(validateSse(encode([...valid, valid.at(-1)]), "rag").reason, "unexpected_event");
});

test("Agent needs a matching run and every planned read step in order", () => {
  const frames = parseSse(success("agent")).frames;
  frames[2].event.step.id = "wrong-step";
  assert.equal(validateSse(encode(frames), "agent").reason, "identity_mismatch");
  const valid = parseSse(success("agent")).frames;
  assert.equal(validateSse(encode([valid[0], valid[1], valid[3]]), "agent").reason, "sequence_mismatch");
  assert.equal(validateSse(success("agent"), "agent", { run_id: "other" }).reason, "identity_mismatch");
});

test("awaiting approval, cancelled and failed are not read-only success", () => {
  for (const status of ["awaiting_approval", "cancelled", "failed"]) {
    const frames = parseSse(success("agent")).frames;
    frames.at(-1).event.status = status;
    assert.equal(validateSse(encode(frames), "agent").reason, "terminal_failure");
  }
  const frames = parseSse(success("agent")).frames;
  frames[1].event.steps[0].tool = "create_ticket";
  assert.equal(validateSse(encode(frames), "agent").reason, "unexpected_write_plan");
});

test("error before started retains budget cause and its denominator", () => {
  assert.equal(validateSse('data: {"type":"error","code":"model_budget_exhausted"}\n\n', "agent").reason,
    "budget_rejected");
});

test("verifier unavailable is infrastructure failure despite a complete SSE protocol", () => {
  const frames = parseSse(success("rag")).frames;
  frames.at(-1).event.verification_status = "unsupported";
  frames.at(-1).event.verification_reason = "verifier_unavailable";
  const result = validateSse(encode(frames), "rag");
  assert.equal(result.ok, false);
  assert.equal(result.reason, "infrastructure_error");
  assert.equal(result.protocol_complete, true);
  assert.equal(result.delivery_outcome, "verification_failure");
  assert.deepEqual(result.failure_codes, ["verifier_unavailable"]);
});

test("legal no-context refusal is a separate delivery and has no provisional token", () => {
  const frames = parseSse(success("rag")).frames;
  frames[2].event.provisional = false;
  frames.at(-1).event.verification_status = "unsupported";
  frames.at(-1).event.verification_reason = "no_context";
  const result = validateSse(encode(frames), "rag");
  assert.equal(result.ok, true);
  assert.equal(result.protocol_complete, true);
  assert.equal(result.delivery_outcome, "refusal");
  assert.equal(result.first_delta_seen, true);
  assert.equal(result.first_provisional_delta_seen, false);
});

test("HTTP permission/budget/timeout failures and content type stay distinct", () => {
  assert.equal(httpFailure({ status: 403 }), "permission_denied");
  assert.equal(httpFailure({ status: 429, body: '{"detail":{"code":"model_budget_exhausted"}}' }), "budget_rejected");
  assert.equal(httpFailure({ status: 429, body: "{}" }), "rate_limited");
  assert.equal(httpFailure({ status: 503 }), "infrastructure_error");
  assert.equal(httpFailure({ status: 0, error_code: 1050 }), "timeout");
  assert.equal(validateStreamResponse({ status: 200, error_code: 1050, body: success("rag") }, "rag").reason,
    "timeout");
  assert.equal(validateStreamResponse({ status: 200, headers: {}, body: success("rag") }, "rag").reason,
    "invalid_response");
});

test("k6 HTTP error codes do not turn status responses into transport errors", () => {
  for (const [status, error_code, reason] of [
    [401, 1401, "permission_denied"], [403, 1403, "permission_denied"],
    [429, 1429, "rate_limited"], [500, 1500, "infrastructure_error"],
    [503, 1503, "infrastructure_error"],
  ]) {
    assert.equal(httpFailure({ status, error_code, error: `status code: ${status}` }), reason);
  }
  assert.equal(httpFailure({ status: 429, error_code: 1429,
    body: '{"detail":{"code":"model_budget_exhausted"}}' }), "budget_rejected");
  assert.equal(httpFailure({ status: 0, error_code: 1101 }), "transport_error");
  assert.equal(httpFailure({ status: 200, error_code: 1050 }), "timeout");
  const interrupted = { status: 200, error_code: 1000, error: "unexpected EOF",
    headers: { "Content-Type": "text/event-stream" }, body: success("rag") };
  assert.equal(validateStreamResponse(interrupted, "rag").ok, false);
  assert.equal(validateStreamResponse(interrupted, "rag").reason, "transport_error");
});

test("document-list success requires a JSON array of objects", () => {
  const response = (body, contentType = "application/json") =>
    ({ status: 200, headers: { "Content-Type": contentType }, body });
  for (const body of ["[]", '[{"id":"synthetic-document"}]']) {
    assert.equal(validateDocumentListResponse(response(body)).ok, true);
  }
  for (const body of ["{}", "null", '["document"]', "[null]", "[[]]", "[1]", "[true]", "not-json"]) {
    assert.equal(validateDocumentListResponse(response(body)).reason, "invalid_response");
  }
  assert.equal(validateDocumentListResponse(response("<html>maintenance</html>", "text/html")).ok, false);
  assert.equal(validateDocumentListResponse(response("[]", "text/plain")).ok, false);
  assert.equal(validateDocumentListResponse({ status: 401 }).reason, "permission_denied");
  assert.equal(validateDocumentListResponse({ ...response("[]"), error_code: 1050 }).reason, "timeout");
});
