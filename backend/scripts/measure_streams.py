"""Measure client-observed SSE events without importing app settings or a Judge.

Local contract/timing check (opens only a loopback fixture server):
    python scripts/measure_streams.py --fixture --output ../.runtime/streams.json
Authorized API measurement (the two POSTs create conversations/Agent runs):
    MEASURE_TOKEN=... python scripts/measure_streams.py --base-url http://127.0.0.1 \
        --kb-id <uuid> --runtime-snapshot <sanitized.json> --output <report.json>

RAG TTFT is request start -> first nonempty delta (a provisional draft, not
verified delivery). Final completion is request start -> matching successful
done. The Agent endpoint emits no tokens, so Agent TTFT is always null. EOF,
failure elapsed time, and final done time are separate. No offline Judge runs.
--serve-fixture also serves synthetic login/documents for the k6 smoke profile.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import subprocess
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_KB = "00000000-0000-4000-8000-000000000001"
IDENTITIES = {
    "turn": "11111111-1111-4111-8111-111111111111",
    "conversation": "22222222-2222-4222-8222-222222222222",
    "user_message": "33333333-3333-4333-8333-333333333333",
    "message": "44444444-4444-4444-8444-444444444444",
    "run": "55555555-5555-4555-8555-555555555555",
    "step": "66666666-6666-4666-8666-666666666666",
    "other": "77777777-7777-4777-8777-777777777777",
}
EVENT_TYPES = {
    "started", "phase", "delta", "verification", "correction_start", "error", "done",
    "budget_degraded", "run_started", "plan", "step_completed", "approval_required",
}


def classify_error(code: Any, status: int = 0) -> str:
    value = code if isinstance(code, str) else ""
    if re.search(r"timeout|timed_out", value):
        return "timeout"
    if re.search(r"budget|quota|call_limit_reached", value):
        return "budget_rejected"
    if status in (401, 403) or re.search(r"permission|access_denied|forbidden", value):
        return "permission_denied"
    if status == 429:
        return "rate_limited"
    if status >= 500 or re.search(
        r"generation_failed|verifier_unavailable|provider|pricing|lease|execution_failed|tool_failed", value
    ):
        return "infrastructure_error"
    return "http_error" if status else "stream_error"


def present(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


PROTOCOL_FAILURES = {
    "invalid_sse", "missing_done", "identity_mismatch", "sequence_mismatch",
    "unexpected_event", "invalid_response", "unexpected_write_plan",
}
TERMINAL_MODEL_FAILURES = {
    "generation_failed", "verifier_unavailable", "budget_exhausted",
    "workspace_budget_circuit", "call_limit_reached",
}


def rag_delivery_outcome(status: Any, reason: Any) -> str:
    status = status if isinstance(status, str) else ""
    reason = reason if isinstance(reason, str) else ""
    if reason == "verifier_unavailable":
        return "verification_failure"
    if reason == "generation_failed":
        return "generation_failure"
    if reason in {"budget_exhausted", "workspace_budget_circuit", "call_limit_reached"}:
        return "budget_failure"
    if reason in {"no_context", "no_relevant_context"} or status == "unsupported":
        return "refusal"
    return "answer" if status in {"supported", "partial"} else "unknown"


class SseDecoder:
    """Dispatch only on blank lines; an unterminated data frame is not done."""

    def __init__(self) -> None:
        self.data: list[str] = []
        self.event_id: str | None = None
        self.unfinished = False

    def feed(self, line: str) -> tuple[str | None, dict] | None:
        if line:
            if line.startswith(":"):
                return None
            self.unfinished = True
            field, separator, value = line.partition(":")
            value = value.removeprefix(" ") if separator else ""
            if field == "data":
                self.data.append(value)
            elif field == "id":
                self.event_id = value
            return None
        data, event_id = self.data, self.event_id
        self.data, self.event_id, self.unfinished = [], None, False
        if not data:
            return None
        event = json.loads("\n".join(data))
        if not isinstance(event, dict):
            raise ValueError("invalid_sse")
        return event_id, event


class StreamContract:
    """Python counterpart of infra/loadtests/sse-contract.js, tested on shared fixtures."""

    def __init__(self, kind: str, expected: dict | None = None) -> None:
        if kind not in ("rag", "agent"):
            raise ValueError("Unknown stream kind")
        self.kind = kind
        self.expected = expected or {}
        self.reason: str | None = None
        self.failure_reasons: list[str] = []
        self.failure_codes: list[str] = []
        self.delivery_outcome = "unknown"
        self.verification_status: str | None = None
        self.verification_reason: str | None = None
        self.started = False
        self.done = False
        self.identity: str | None = None
        self.conversation_id: str | None = None
        self.user_message_id: str | None = None
        self.sequence = 0
        self.plan: list[dict] | None = None
        self.completed_steps = 0
        self.event_count = 0

    def reject(self, reason: str) -> None:
        self.reason = self.reason or reason
        if reason not in self.failure_reasons:
            self.failure_reasons.append(reason)

    def failure_code(self, code: Any) -> None:
        if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", code) and code not in self.failure_codes:
            self.failure_codes.append(code)

    def accept(self, frame_id: str | None, event: dict) -> None:
        self.event_count += 1
        if self.done:
            self.reject("unexpected_event")
        event_type = event.get("type")
        if not isinstance(event_type, str):
            self.reject("invalid_sse")
            return
        if self.kind == "rag":
            turn_id = event.get("turn_id")
            if not present(turn_id):
                self.reject("identity_mismatch")
            if self.identity is None:
                self.identity = turn_id
            if turn_id != self.identity or (
                self.expected.get("turn_id") and turn_id != self.expected["turn_id"]
            ):
                self.reject("identity_mismatch")
            sequence = event.get("sequence")
            if type(sequence) is not int or sequence != self.sequence + 1:
                self.reject("sequence_mismatch")
            if event.get("event_id") != f"{turn_id}:{sequence}" or frame_id != event.get(
                "event_id"
            ):
                self.reject("identity_mismatch")
            self.sequence = sequence if type(sequence) is int else 0
            if event_type not in {
                "started", "phase", "delta", "verification", "correction_start", "error", "done"
            }:
                self.reject("unexpected_event")
            if event_type == "started":
                if self.started or sequence != 1:
                    self.reject("unexpected_event")
                self.started = True
                self.conversation_id = event.get("conversation_id")
                self.user_message_id = event.get("user_message_id")
                if not present(self.conversation_id) or not present(self.user_message_id) or (
                    self.expected.get("conversation_id")
                    and self.conversation_id != self.expected["conversation_id"]
                ):
                    self.reject("identity_mismatch")
            elif event_type != "error" and not self.started:
                self.reject("unexpected_event")
            if "conversation_id" in event and event["conversation_id"] != self.conversation_id:
                self.reject("identity_mismatch")
            if event_type == "delta" and not isinstance(event.get("delta"), str):
                self.reject("invalid_sse")
            if event_type == "done":
                if not present(event.get("message_id")) or event["message_id"] == self.user_message_id:
                    self.reject("identity_mismatch")
                if not present(event.get("conversation_id")) or (
                    event["conversation_id"] != self.conversation_id
                ):
                    self.reject("identity_mismatch")
                raw_status = event.get("verification_status")
                self.verification_status = raw_status if isinstance(raw_status, str) and raw_status in {"supported", "partial", "unsupported"} else None
                raw_reason = event.get("verification_reason")
                self.verification_reason = raw_reason if isinstance(raw_reason, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", raw_reason) else None
                self.delivery_outcome = rag_delivery_outcome(self.verification_status, self.verification_reason)
                if self.verification_reason in TERMINAL_MODEL_FAILURES:
                    self.failure_code(event["verification_reason"])
                    self.reject(classify_error(event["verification_reason"]))
                self.done = True
        else:
            if event_type not in {
                "budget_degraded", "run_started", "plan", "step_completed", "approval_required",
                "delta", "correction_start", "error", "done",
            }:
                self.reject("unexpected_event")
            if event_type == "run_started":
                if self.started or not present(event.get("run_id")):
                    self.reject("identity_mismatch")
                self.started = True
                self.identity = event.get("run_id")
                if event.get("status") != "running":
                    self.reject("unexpected_event")
            elif event_type not in {"budget_degraded", "error"} and not self.started:
                self.reject("unexpected_event")
            if "run_id" in event and (event["run_id"] != self.identity or (
                self.expected.get("run_id") and event["run_id"] != self.expected["run_id"]
            )):
                self.reject("identity_mismatch")
            if event_type == "budget_degraded" and self.started:
                self.reject("unexpected_event")
            if event_type in {"delta", "correction_start"}:
                planned = (self.plan or [])[self.completed_steps:self.completed_steps + 1]
                if not planned or not isinstance(planned[0], dict) or (
                    planned[0].get("tool") != "search_knowledge"
                    or event.get("step_id") != planned[0].get("id")
                    or event.get("run_id") != self.identity
                ):
                    self.reject("identity_mismatch")
                if event_type == "delta" and not isinstance(event.get("delta"), str):
                    self.reject("invalid_sse")
            if event_type == "plan":
                steps = event.get("steps")
                if self.plan is not None or not isinstance(steps, list) or not steps:
                    self.reject("unexpected_event")
                else:
                    self.plan = steps
                    ids: set[str] = set()
                    for index, step in enumerate(steps, 1):
                        if not isinstance(step, dict):
                            self.reject("sequence_mismatch")
                            continue
                        if not present(step.get("id")) or step["id"] in ids or (
                            step.get("sequence") != index
                        ):
                            self.reject("sequence_mismatch")
                        if present(step.get("id")):
                            ids.add(step["id"])
                        if step.get("tool") not in ("search_knowledge", "get_ticket"):
                            self.reject("unexpected_write_plan")
            if event_type == "step_completed":
                planned = (self.plan or [])[self.completed_steps:self.completed_steps + 1]
                step = event.get("step")
                if not planned or not isinstance(step, dict) or (
                    step.get("sequence") != self.completed_steps + 1
                ):
                    self.reject("sequence_mismatch")
                elif not isinstance(planned[0], dict) or (
                    planned[0].get("id") != step.get("id")
                    or planned[0].get("tool") != step.get("tool")
                ):
                    self.reject("identity_mismatch")
                if not isinstance(step, dict) or step.get("status") != "completed":
                    self.reject("terminal_failure")
                self.completed_steps += 1
            if event_type == "approval_required":
                self.reject("terminal_failure")
            if event_type == "done":
                if not present(event.get("run_id")) or event["run_id"] != self.identity:
                    self.reject("identity_mismatch")
                if event.get("status") != "completed":
                    self.reject("terminal_failure")
                if not self.plan or self.completed_steps != len(self.plan):
                    self.reject("sequence_mismatch")
                self.delivery_outcome = "agent_completed" if event.get("status") == "completed" else "agent_failure"
                self.done = True
        if event_type == "error":
            self.failure_code(event.get("code"))
            self.reject(classify_error(event.get("code")))

    def finish(self) -> str:
        if not self.done:
            self.reject("missing_done")
        return self.reason or "ok"


async def measure_stream(
    client: Any, *, url: str, kind: str, token: str, question: str,
    timeout: float = 50, expected: dict | None = None,
) -> dict[str, Any]:
    import httpx

    contract = StreamContract(kind, expected)
    decoder = SseDecoder()
    started = time.perf_counter()
    first_event_ms = first_delta_ms = observed_done_ms = None
    first_provisional_delta_ms = None
    observations: list[dict] = []
    status = 0
    transport_reason = None
    payload: dict[str, str] = {"question": question}
    if kind == "rag" and expected and expected.get("conversation_id"):
        payload["conversation_id"] = expected["conversation_id"]
    try:
        async with asyncio.timeout(timeout):
            async with client.stream(
                "POST", url, json=payload,
                headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"},
            ) as response:
                status = response.status_code
                if status != 200:
                    raw = await response.aread()
                    code = ""
                    try:
                        body = json.loads(raw)
                        detail = body.get("detail", body)
                        code = detail.get("code", "") if isinstance(detail, dict) else detail
                    except (ValueError, AttributeError):
                        pass
                    contract.reject(classify_error(code, status))
                elif not response.headers.get("content-type", "").lower().startswith(
                    "text/event-stream"
                ):
                    contract.reject("invalid_response")
                else:
                    async for line in response.aiter_lines():
                        try:
                            frame = decoder.feed(line)
                        except ValueError:
                            contract.reject("invalid_sse")
                            continue
                        if frame is None:
                            continue
                        elapsed = (time.perf_counter() - started) * 1000
                        event_id, event = frame
                        if first_event_ms is None:
                            first_event_ms = elapsed
                        if event.get("type") == "delta" and (
                            isinstance(event.get("delta"), str) and event["delta"]
                        ) and first_delta_ms is None:
                            first_delta_ms = elapsed
                        if event.get("type") == "delta" and (
                            isinstance(event.get("delta"), str) and event["delta"]
                            and event.get("provisional") is True
                        ) and first_provisional_delta_ms is None:
                            first_provisional_delta_ms = elapsed
                        if event.get("type") == "done" and observed_done_ms is None:
                            observed_done_ms = elapsed
                        # Never retain questions, token text, citations, credentials or errors.
                        event_type = event.get("type")
                        safe_type = event_type if isinstance(event_type, str) and (
                            event_type in EVENT_TYPES
                        ) else "unknown"
                        observations.append({"type": safe_type, "elapsed_ms": elapsed})
                        contract.accept(event_id, event)
                    if decoder.unfinished:
                        contract.reject("invalid_sse")
    except (TimeoutError, httpx.TimeoutException):
        transport_reason = "timeout"
    except httpx.HTTPError:
        transport_reason = "transport_error"
    elapsed = (time.perf_counter() - started) * 1000
    if transport_reason:
        contract.reject(transport_reason)
    reason = contract.finish()
    ok = reason == "ok"
    return {
        "kind": kind, "ok": ok, "reason": reason, "http_status": status,
        "event_count": contract.event_count, "done_seen": contract.done,
        "protocol_complete": contract.started and contract.done and not transport_reason
            and not any(value in PROTOCOL_FAILURES for value in contract.failure_reasons),
        "delivery_outcome": contract.delivery_outcome,
        "verification_status": contract.verification_status,
        "verification_reason": contract.verification_reason,
        "failure_reasons": contract.failure_reasons, "failure_codes": contract.failure_codes,
        "first_event_ms": first_event_ms, "first_delta_ms": first_delta_ms,
        "first_provisional_delta_ms": first_provisional_delta_ms,
        "observed_done_ms": observed_done_ms,
        "final_completion_ms": observed_done_ms if ok else None,
        "request_elapsed_ms": elapsed, "eof_ms": None if transport_reason else elapsed,
        "events": observations,
    }


def distribution(values: list[float]) -> dict:
    ordered = sorted(values)
    return {"count": len(ordered), **{
        label: ordered[max(0, math.ceil(len(ordered) * quantile) - 1)] if ordered else None
        for label, quantile in (("p50", .5), ("p95", .95), ("p99", .99))
    }}


def summarize(results: list[dict]) -> dict:
    summaries = {}
    for kind in ("rag", "agent"):
        rows = [row for row in results if row["kind"] == kind]
        groups = {}
        for outcome, ok in (("success", True), ("failure", False)):
            group = [row for row in rows if row["ok"] == ok]
            groups[outcome] = {
                "count": len(group),
                "request_elapsed_ms": distribution([row["request_elapsed_ms"] for row in group]),
                "first_delta_ms": distribution([
                    row["first_delta_ms"] for row in group if row["first_delta_ms"] is not None
                ]),
                "ttft_missing_count": sum(row["first_delta_ms"] is None for row in group),
                "first_provisional_delta_ms": distribution([
                    row["first_provisional_delta_ms"] for row in group
                    if row.get("first_provisional_delta_ms") is not None
                ]),
                "final_completion_ms": distribution([
                    row["final_completion_ms"] for row in group
                    if row["final_completion_ms"] is not None
                ]),
            }
        successes = sum(row["ok"] for row in rows)
        summaries[kind] = {
            "attempted": len(rows), "succeeded": successes, "failed": len(rows) - successes,
            "success_rate": successes / len(rows) if rows else None,
            "failure_reasons": dict(Counter(row["reason"] for row in rows if not row["ok"])),
            "http_status_counts": dict(Counter(str(row["http_status"]) for row in rows)),
            "ttft_applicability": "first_nonempty_delta" if kind == "rag" or any(
                row.get("first_delta_ms") is not None for row in rows
            ) else "no_token_events",
            "delivery_counts": dict(Counter(row.get("delivery_outcome", "unknown") for row in rows)),
            "latency_by_delivery": {outcome: {
                "count": sum(row["ok"] and row.get("delivery_outcome", "unknown") == outcome for row in rows),
                **{key: distribution([row[key] for row in rows if row["ok"] and row.get("delivery_outcome", "unknown") == outcome and row.get(key) is not None])
                   for key in ("first_provisional_delta_ms", "final_completion_ms", "request_elapsed_ms")},
            } for outcome in sorted({row.get("delivery_outcome", "unknown") for row in rows})},
            "legacy_success_scope": "All successful deliveries; answer/refusal latency is separated in latency_by_delivery.",
            **groups,
        }
    return summaries


def fixture_events(kind: str) -> list[dict]:
    if kind == "rag":
        return [
            {"type": "started", "conversation_id": IDENTITIES["conversation"],
             "user_message_id": IDENTITIES["user_message"]},
            {"type": "phase", "stage": "retrieving"},
            {"type": "delta", "delta": "synthetic draft", "provisional": True},
            {"type": "verification", "supported": True, "status": "supported"},
            {"type": "done", "conversation_id": IDENTITIES["conversation"],
             "message_id": IDENTITIES["message"], "verification_status": "supported",
             "verification_reason": "grounded", "citations": []},
        ]
    step = {"id": IDENTITIES["step"], "sequence": 1, "tool": "get_ticket"}
    return [
        {"type": "run_started", "run_id": IDENTITIES["run"], "status": "running"},
        {"type": "plan", "steps": [{**step, "status": "planned", "arguments": {}}]},
        {"type": "step_completed", "step": {**step, "status": "completed"}},
        {"type": "done", "run_id": IDENTITIES["run"], "status": "completed"},
    ]


def encode_fixture(kind: str, events: list[dict]) -> str:
    frames = []
    for sequence, event in enumerate(events, 1):
        prefix = ""
        if kind == "rag":
            turn = event.get("turn_id", IDENTITIES["turn"])
            seq = event.get("sequence", sequence)
            event = {**event, "turn_id": turn, "sequence": seq, "event_id": f"{turn}:{seq}"}
            prefix = f"id: {event['event_id']}\n"
        frames.append(f"{prefix}data: {json.dumps(event)}\n\n")
    return "".join(frames)


def fixture_cases() -> list[dict]:
    cases = []
    for kind in ("rag", "agent"):
        for scenario, reason in (("success", "ok"), ("error", "infrastructure_error"),
                                 ("disconnect", "missing_done"),
                                 ("wrong_identity", "identity_mismatch")):
            events = fixture_events(kind)
            if scenario == "error":
                events[-2] = {"type": "error", "code": "provider_error", "message": "fixture"}
                if kind == "agent":
                    events[-1]["status"] = "failed"
            elif scenario == "disconnect":
                events = events[:-2]
            elif scenario == "wrong_identity":
                events[-1]["turn_id" if kind == "rag" else "run_id"] = IDENTITIES["other"]
            cases.append({"name": f"{kind}_{scenario}", "kind": kind,
                          "body": encode_fixture(kind, events), "reason": reason})
    for verification_reason, reason in (("generation_failed", "infrastructure_error"),
                                        ("verifier_unavailable", "infrastructure_error"),
                                        ("call_limit_reached", "budget_rejected"),
                                        ("no_context", "ok"),
                                        ("no_relevant_context", "ok")):
        events = fixture_events("rag")
        events[-1].update(verification_status="unsupported", verification_reason=verification_reason)
        if verification_reason in {"no_context", "no_relevant_context"}:
            events[2].update(delta="synthetic refusal", provisional=False)
        cases.append({"name": f"rag_{verification_reason}", "kind": "rag",
                      "body": encode_fixture("rag", events), "reason": reason})
    events = fixture_events("agent")
    events[1]["steps"][0]["tool"] = "search_knowledge"
    events[2]["step"]["tool"] = "search_knowledge"
    events.insert(2, {"type": "delta", "run_id": IDENTITIES["run"],
                      "step_id": IDENTITIES["step"], "delta": "synthetic answer", "provisional": True})
    cases.append({"name": "agent_knowledge_delta", "kind": "agent",
                  "body": encode_fixture("agent", events), "reason": "ok"})
    events[2]["step_id"] = IDENTITIES["other"]
    cases.append({"name": "agent_knowledge_wrong_step", "kind": "agent",
                  "body": encode_fixture("agent", events), "reason": "identity_mismatch"})
    return cases


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, _format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"[]")

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path == "/api/v1/auth/login":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "fixture_auth=synthetic-fixture-token; Path=/; HttpOnly")
            self.send_header("Set-Cookie", "fixture_csrf=synthetic-fixture-csrf; Path=/")
            self.end_headers()
            self.wfile.write(b'{"access_token":"synthetic-fixture-token","csrf_token":"synthetic-fixture-csrf"}')
            return
        # Match the application boundary: having an auth cookie requires CSRF
        # double submit, even when the same request also sends a Bearer token.
        cookies = SimpleCookie(self.headers.get("Cookie", ""))
        if cookies.get("fixture_auth") and (
            not cookies.get("fixture_csrf")
            or cookies["fixture_csrf"].value != self.headers.get("X-CSRF-Token", "")
        ):
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"detail":{"code":"csrf_failed"}}')
            return
        kind = "agent" if self.path.endswith("/agent-runs") else "rag"
        scenario = json.loads(body).get("question", "").removeprefix("fixture:")
        name = f"{kind}_{scenario}"
        case = next((item for item in fixture_cases() if item["name"] == name), None)
        data = case["body"] if case else encode_fixture(kind, fixture_events(kind))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            for block in data.split("\n\n")[:-1]:
                time.sleep(.02)
                self.wfile.write((block + "\n\n").encode())
                self.wfile.flush()
            # Demonstrate that observed done and fully buffered response differ.
            time.sleep(.05)
        except (BrokenPipeError, ConnectionResetError):
            pass


def start_fixture(port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", port), FixtureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}"


RUNTIME_KEYS = {
    "llm_provider", "llm_model", "embedding_provider", "embedding_model", "rerank_provider",
    "rerank_model", "enable_query_rewrite", "enable_verifier", "enable_regenerate",
    "enable_llm_contextualizer", "enable_agentic", "enable_graphrag", "vector_top_k",
    "keyword_top_k", "rrf_k", "rerank_top_k", "max_generation_context_chunks",
    "llm_max_output_tokens", "workspace_budget_state", "primary_provider", "primary_model",
    "fallback_provider", "fallback_model",
}


def runtime_evidence(path: str | None) -> dict:
    if not path:
        return {"verification": "unverified", "runtime_settings": None,
                "note": "No runtime evidence supplied. K6_REAL_PROVIDER does not select a route."}
    source = Path(path).resolve()
    if source.name.startswith(".env"):
        raise ValueError("runtime snapshot must be sanitized JSON, never a .env file")
    payload = json.loads(source.read_text())
    if not isinstance(payload, dict):
        raise ValueError("runtime snapshot must be an object")
    raw = payload.get("runtime_settings", payload.get("runtime_fingerprint", payload))
    if not isinstance(raw, dict):
        raise ValueError("runtime snapshot must contain a runtime_settings object")
    safe = {key: value for key, value in raw.items() if key in RUNTIME_KEYS and (
        value is None or type(value) in (str, bool, int)
        or (type(value) is float and math.isfinite(value))
    )}
    return {
        "verification": "operator_supplied_not_independently_verified",
        "source": "supplied_sanitized_snapshot",
        "artifact_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "runtime_settings": safe,
        "note": "A supplied snapshot is evidence of configuration, not of each request's fallback route.",
    }


def code_state() -> dict:
    def git(*args: str) -> str | None:
        try:
            result = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
        except FileNotFoundError:
            # 冻结工具镜像无需安装 Git；缺失信息保留 null。
            return None
        return result.stdout.strip() if result.returncode == 0 else None

    status = git("status", "--porcelain")
    return {"revision": git("rev-parse", "HEAD"),
            "worktree_dirty": bool(status) if status is not None else None,
            "measurement_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "loadtest_script_sha256": hashlib.sha256(
                (ROOT / "infra/loadtests/small-team.js").read_bytes()).hexdigest(),
            "sse_contract_sha256": hashlib.sha256(
                (ROOT / "infra/loadtests/sse-contract.js").read_bytes()).hexdigest()}


def positive_number(value: str, name: str, *, integer: bool = False) -> float | int:
    try:
        number = float(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(number) or number <= 0 or (integer and not number.is_integer()):
        raise ValueError(f"{name} must be a finite positive {'integer' if integer else 'number'}")
    return int(number) if integer else number


def k6_manifest(environ: dict[str, str]) -> dict:
    names = {
        "login_vus": ("K6_LOGIN_VUS", "50"), "stream_vus": ("K6_STREAM_VUS", "10"),
        "readonly_rate_per_second": ("K6_READONLY_RPS", "50"),
        "readonly_preallocated_vus": ("K6_READONLY_PREALLOCATED_VUS", "50"),
        "readonly_max_vus": ("K6_READONLY_MAX_VUS", "120"),
        "stream_iterations_per_vu_cap": ("K6_MAX_STREAM_CALLS_PER_VU", "30"),
    }
    load = {key: positive_number(environ.get(name, default), name, integer=True)
            for key, (name, default) in names.items()}
    scope = environ.get("K6_RUN_SCOPE", "unspecified")
    if scope not in {"unspecified", "controlled_loopback_fixture", "isolated_local", "staging", "production"}:
        raise ValueError("K6_RUN_SCOPE must use a known scope label")
    duration = environ.get("K6_PROFILE_DURATION") or environ.get("K6_DURATION") or "30m"
    sustained = duration == "30m"
    if not sustained and (
        environ.get("K6_ALLOW_SHORT_PROFILE") != "1" or scope == "unspecified"
    ):
        raise ValueError("short profiles require K6_ALLOW_SHORT_PROFILE=1 and an explicit K6_RUN_SCOPE")
    auth_strategy = environ.get("K6_AUTH_STRATEGY") or "per_vu"
    if auth_strategy not in {"per_vu", "per_request", "preauthenticated"}:
        raise ValueError("K6_AUTH_STRATEGY must be per_vu, per_request or preauthenticated")
    required_load_gate = environ.get("K6_REQUIRE_SUSTAINED_LOAD") or "0"
    if required_load_gate not in {"0", "1"}:
        raise ValueError("K6_REQUIRE_SUSTAINED_LOAD must be 0 or 1")
    enforce_load_validity = sustained or required_load_gate == "1"
    if environ.get("K6_HTTP_DEBUG", "") not in {"", "false", "0"}:
        raise ValueError("K6_HTTP_DEBUG is forbidden because HTTP traces can expose credentials")
    if load["readonly_preallocated_vus"] > load["readonly_max_vus"]:
        raise ValueError("K6_READONLY_PREALLOCATED_VUS exceeds K6_READONLY_MAX_VUS")
    flag = environ.get("K6_REAL_PROVIDER", "0")
    if flag not in {"0", "1"}:
        raise ValueError("K6_REAL_PROVIDER must be 0 or 1")
    pairs = load["stream_vus"] * load["stream_iterations_per_vu_cap"]
    cost: dict[str, Any] = {"guard_enabled": flag == "1", "estimated_upper_usd": None}
    if flag == "1":
        if environ.get("K6_PROVIDER_QUOTA_CONFIRMED") != "1":
            raise ValueError("confirm provider quota with K6_PROVIDER_QUOTA_CONFIRMED=1")
        required = ("K6_MAX_COST_USD", "EVAL_MAX_COST_USD", "K6_ESTIMATED_COST_PER_STREAM_USD")
        limits = {name: positive_number(environ.get(name, "0"), name) for name in required}
        upper = pairs * 2 * limits["K6_ESTIMATED_COST_PER_STREAM_USD"]
        if upper > limits["K6_MAX_COST_USD"]:
            raise ValueError("RAG + Agent estimated stream cost exceeds K6_MAX_COST_USD")
        cost.update(estimated_upper_usd=upper, **limits)
    load.update(duration=duration,
                profile_kind="sustained_30m" if sustained else "short_smoke",
                sustained_load_required=sustained,
                sustained_gates_required=enforce_load_validity,
                required_sustained_gates=["stream_cap_skips == 0", "dropped_iterations == 0"],
                max_rag_stream_requests=pairs, max_agent_stream_requests=pairs,
                max_total_stream_requests=pairs * 2,
                cap_semantics="Legacy K6_MAX_STREAM_CALLS_PER_VU caps paired iterations; each sends up to two streams.",
                after_cap=("The load-validity gate fails and aborts when VUs exhaust the cap."
                           if enforce_load_validity else "VUs sleep; this short smoke is not sustained-load evidence."))
    return {
        "schema_version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
        "declared_scope": scope,
        "code": code_state(), "load": load, "cost": cost,
        "authentication": {
            "strategy": auth_strategy,
            "transport": "bearer_only",
            "cookie_jar": "isolated_per_http_request",
            "login_pressure_scenario": "always_per_request",
            "http_debug_logging": "disabled",
            "stream_and_readonly": (
                "share one setup login token before timed scenarios; configured login VUs remain active"
                if auth_strategy == "preauthenticated"
                else "reuse a token per VU"
                if auth_strategy == "per_vu"
                else "legacy: login once per paired RAG+Agent iteration and once per readonly iteration"
            ),
            "on_401": "record failure, clear VU cache, authenticate on next iteration",
            "hidden_retries": 0,
        },
        "provider_evidence": runtime_evidence(environ.get("K6_RUNTIME_SNAPSHOT")),
        "routing_note": "K6_REAL_PROVIDER only enables cost checks. It does not configure the backend.",
        "cost_note": "This is an estimate, not a billing cap. Each stream estimate must include internal model calls, retries, retrieval and memory extraction. EVAL_MAX_COST_USD is a separate evaluation budget.",
    }


def write_report(path: str, report: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")


async def run_measurement(args: argparse.Namespace) -> dict:
    import httpx

    server = None
    if args.fixture:
        server, base_url = start_fixture()
        kb_id, token = FIXTURE_KB, "synthetic-fixture-token"
        cases = [(item["kind"], item["name"].removeprefix(item["kind"] + "_"), item["reason"])
                 for item in fixture_cases()]
        evidence = {"verification": "controlled_local_fixture", "runtime_settings": {
            "llm_provider": "fixture", "llm_model": "none", "embedding_provider": "fixture",
            "embedding_model": "none", "rerank_provider": "none", "rerank_model": "none",
        }, "external_provider_calls": 0}
    else:
        base_url, kb_id = args.base_url.rstrip("/"), args.kb_id
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or (
            parsed.password or parsed.query or parsed.fragment
        ):
            raise ValueError("base URL must be an http(s) URL without credentials/query/fragment")
        token = os.environ.get(args.token_env, "")
        if not token or not kb_id:
            raise ValueError("kb-id and the configured token environment variable are required")
        kinds = ("rag", "agent") if args.kind == "both" else (args.kind,)
        cases = [(kind, "api", None) for _ in range(args.repeats) for kind in kinds]
        evidence = runtime_evidence(args.runtime_snapshot)
    results = []
    try:
        async with httpx.AsyncClient(timeout=args.timeout, trust_env=False, follow_redirects=False) as client:
            for kind, case, expected_reason in cases:
                question = f"fixture:{case}" if args.fixture else (
                    args.rag_question if kind == "rag" else args.agent_question
                )
                suffix = "chat" if kind == "rag" else "agent-runs"
                result = await measure_stream(
                    client, url=f"{base_url}/api/v1/knowledge-bases/{kb_id}/{suffix}", kind=kind,
                    token=token, question=question, timeout=args.timeout,
                )
                result["case"] = case
                if expected_reason is not None:
                    result["expected_reason"] = expected_reason
                    result["expectation_met"] = result["reason"] == expected_reason
                results.append(result)
    finally:
        if server:
            server.shutdown()
            server.server_close()
    return {
        "schema_version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
        "scope": "controlled_loopback_fixture" if args.fixture else "authorized_api_measurement",
        "code": code_state(), "provider_evidence": evidence,
        "load": {"concurrency": 1, "requested_streams": len(cases), "attempted_streams": len(results),
                 "request_timeout_seconds": args.timeout, "retries": 0},
        "timing_contract": {
            "first_delta_ms": "client request start -> first nonempty RAG delta; may be provisional or a fallback message; Agent has no token events",
            "first_provisional_delta_ms": "client request start -> first nonempty provisional RAG delta; null when no draft token was emitted",
            "final_completion_ms": "client request start -> successful identity-checked done; success only",
            "observed_done_ms": "client request start -> any done, including failed/invalid terminals",
            "request_elapsed_ms": "client request start -> EOF or failure/timeout, including after-done tail",
            "offline_judge": "not run; no p95_latency_ms field is redefined",
            "quantiles": "nearest-rank; always accompanied by sample counts",
        },
        "summary": summarize(results), "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fixture", action="store_true", help="use a synthetic loopback HTTP server")
    parser.add_argument("--serve-fixture", action="store_true", help="serve synthetic k6 endpoints until stopped")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--dump-fixtures", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--k6-manifest", metavar="PATH", help="validate k6 cost/load and write a safe manifest; no requests")
    parser.add_argument("--output", default=".runtime/stream-measurement.json")
    parser.add_argument("--base-url", default="http://127.0.0.1")
    parser.add_argument("--kb-id", default="")
    parser.add_argument("--token-env", default="MEASURE_TOKEN")
    parser.add_argument("--runtime-snapshot", help="sanitized effective configuration evidence; never a .env file")
    parser.add_argument("--kind", choices=("rag", "agent", "both"), default="both")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=50)
    parser.add_argument("--rag-question", default="请根据知识库说明 VPN 首次接入要求。")
    parser.add_argument("--agent-question", default="查询当前工单状态")
    args = parser.parse_args(argv)
    try:
        if args.dump_fixtures:
            print(json.dumps(fixture_cases()))
            return 0
        if args.k6_manifest:
            write_report(args.k6_manifest, k6_manifest(dict(os.environ)))
            return 0
        if args.serve_fixture:
            server, url = start_fixture(args.port)
            print(json.dumps({"base_url": url, "kb_id": FIXTURE_KB, "scope": "fixture"}), flush=True)
            try:
                threading.Event().wait()
            except KeyboardInterrupt:
                pass
            finally:
                server.shutdown()
                server.server_close()
            return 0
        positive_number(str(args.timeout), "timeout")
        positive_number(str(args.repeats), "repeats", integer=True)
        report = asyncio.run(run_measurement(args))
        write_report(args.output, report)
        print(json.dumps({"output": args.output, "scope": report["scope"], "summary": report["summary"]}))
        return int(any(not row.get("expectation_met", row["ok"]) for row in report["results"]))
    except ValueError as exc:
        parser.exit(2, f"measurement configuration failed: {exc}\n")
    except OSError as exc:
        # Do not echo arbitrary response bodies, URL credentials or provider exceptions.
        parser.exit(2, f"measurement configuration failed ({type(exc).__name__})\n")


if __name__ == "__main__":
    raise SystemExit(main())
