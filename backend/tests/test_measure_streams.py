"""Network-isolated contracts, client timing and cost denominators; no app imports."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import threading
import time
from http.server import ThreadingHTTPServer

import httpx
import pytest

from scripts.measure_streams import (
    FIXTURE_KB,
    FixtureHandler,
    IDENTITIES,
    ROOT,
    SseDecoder,
    StreamContract,
    encode_fixture,
    fixture_cases,
    fixture_events,
    k6_manifest,
    main,
    measure_stream,
    runtime_evidence,
    start_fixture,
    summarize,
)


def test_code_state_without_git_keeps_missing_revision_null(monkeypatch):
    from scripts.measure_streams import code_state

    def missing_git(*args, **kwargs):
        raise FileNotFoundError('git')

    monkeypatch.setattr(subprocess, 'run', missing_git)
    state = code_state()
    assert state['revision'] is None
    assert state['worktree_dirty'] is None
    assert len(state['measurement_script_sha256']) == 64


def validate(body, kind, expected=None):
    contract = StreamContract(kind, expected)
    decoder = SseDecoder()
    for line in body.splitlines():
        try:
            frame = decoder.feed(line)
        except ValueError:
            contract.reject("invalid_sse")
            continue
        if frame is not None:
            contract.accept(*frame)
    if decoder.unfinished:
        contract.reject("invalid_sse")
    return contract.finish()


@pytest.mark.parametrize("fixture", fixture_cases(), ids=lambda fixture: fixture["name"])
def test_shared_wire_contracts(fixture):
    assert validate(fixture["body"], fixture["kind"]) == fixture["reason"]


def test_rag_identity_sequence_framing_and_error_before_started():
    events = fixture_events("rag")
    events[-1]["conversation_id"] = IDENTITIES["other"]
    assert validate(encode_fixture("rag", events), "rag") == "identity_mismatch"
    events = fixture_events("rag")
    events[2]["sequence"] = 9
    assert validate(encode_fixture("rag", events), "rag") == "sequence_mismatch"
    body = encode_fixture("rag", fixture_events("rag"))
    assert validate(body.rstrip(), "rag") == "invalid_sse"
    assert validate(body, "rag", {"conversation_id": IDENTITIES["other"]}) == "identity_mismatch"
    error = [{"type": "error", "code": "user_budget_exhausted"}]
    assert validate(encode_fixture("rag", error), "rag") == "budget_rejected"
    assert validate('data: {"type": []}\n\n', "agent") == "invalid_sse"


@pytest.mark.parametrize("status", ["awaiting_approval", "cancelled", "failed"])
def test_agent_requires_successful_terminal(status):
    events = fixture_events("agent")
    events[-1]["status"] = status
    assert validate(encode_fixture("agent", events), "agent") == "terminal_failure"


def test_agent_checks_plan_step_identity_and_order():
    events = fixture_events("agent")
    events[2]["step"]["id"] = IDENTITIES["other"]
    assert validate(encode_fixture("agent", events), "agent") == "identity_mismatch"
    events = fixture_events("agent")
    events.pop(2)
    assert validate(encode_fixture("agent", events), "agent") == "sequence_mismatch"
    events = fixture_events("agent")
    events[1]["steps"][0]["tool"] = "create_ticket"
    assert validate(encode_fixture("agent", events), "agent") == "unexpected_write_plan"


@pytest.mark.asyncio
async def test_real_loopback_stream_measures_delta_and_done_before_eof():
    server, base_url = start_fixture()
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            results = []
            for kind, suffix in (("rag", "chat"), ("agent", "agent-runs")):
                results.append(await measure_stream(
                    client, url=f"{base_url}/api/v1/knowledge-bases/{FIXTURE_KB}/{suffix}",
                    kind=kind, token="synthetic", question="fixture:success",
                ))
        rag, agent = results
        assert rag["ok"] and agent["ok"]
        assert 0 < rag["first_event_ms"] < rag["first_delta_ms"] < rag["final_completion_ms"]
        assert rag["first_provisional_delta_ms"] == rag["first_delta_ms"]
        # The fixture deliberately keeps the response open after final done.
        assert rag["request_elapsed_ms"] - rag["final_completion_ms"] >= 20
        assert agent["first_delta_ms"] is None
        assert agent["first_provisional_delta_ms"] is None
        assert agent["final_completion_ms"] < agent["request_elapsed_ms"]
        serialized = json.dumps(results)
        assert "synthetic draft" not in serialized and "synthetic-fixture-token" not in serialized
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_final_refusal_delta_does_not_count_as_provisional_ttft():
    events = fixture_events("rag")
    events[2].update(delta="无法基于知识库回答。", provisional=False)
    events[-1].update(verification_status="unsupported", verification_reason="no_context")

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, text=encode_fixture("rag", events), headers={"Content-Type": "text/event-stream"}
    ))) as client:
        result = await measure_stream(client, url="http://fixture.invalid/chat", kind="rag",
                                      token="synthetic", question="fixture")
    assert result["ok"]
    assert result["first_delta_ms"] is not None
    assert result["first_provisional_delta_ms"] is None


@pytest.mark.asyncio
async def test_fixture_enforces_cookie_csrf_but_accepts_bearer_only():
    server, base_url = start_fixture()
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(f"{base_url}/api/v1/auth/login", data={
                "username": "synthetic@fixture.invalid", "password": "synthetic",
            })
            assert response.status_code == 200 and client.cookies.get("fixture_auth")
            url = f"{base_url}/api/v1/knowledge-bases/{FIXTURE_KB}/chat"
            blocked = await client.post(url, json={"question": "fixture:success"},
                                        headers={"Authorization": "Bearer synthetic-fixture-token"})
            assert blocked.status_code == 403
            assert blocked.json()["detail"]["code"] == "csrf_failed"
            client.cookies.clear()
            measured = await measure_stream(client, url=url, kind="rag", token="synthetic-fixture-token",
                                            question="fixture:success")
            assert measured["ok"]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_timeout_and_http_budget_rejection_count_as_failures():
    async def timeout_handler(request):
        await asyncio.sleep(.1)
        return httpx.Response(200, text="unreachable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        result = await measure_stream(client, url="http://fixture.invalid/chat", kind="rag",
                                      token="synthetic", question="fixture", timeout=.01)
    assert result["reason"] == "timeout"
    assert result["final_completion_ms"] is None

    def rejected(request):
        return httpx.Response(429, json={"detail": {"code": "model_budget_exhausted"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(rejected)) as client:
        budget = await measure_stream(client, url="http://fixture.invalid/chat", kind="rag",
                                      token="synthetic", question="fixture")
    summary = summarize([result, budget])["rag"]
    assert summary["attempted"] == summary["failed"] == 2
    assert summary["success_rate"] == 0
    assert summary["failure_reasons"] == {"timeout": 1, "budget_rejected": 1}
    assert summary["success"]["final_completion_ms"]["p95"] is None


def test_success_latency_excludes_failure_latency_and_reports_missing_ttft():
    rows = [
        {"kind": "rag", "ok": True, "reason": "ok", "http_status": 200,
         "first_delta_ms": 10, "final_completion_ms": 30, "request_elapsed_ms": 40},
        {"kind": "rag", "ok": False, "reason": "timeout", "http_status": 200,
         "first_delta_ms": None, "final_completion_ms": None, "request_elapsed_ms": 50000},
    ]
    summary = summarize(rows)["rag"]
    assert summary["attempted"] == 2 and summary["succeeded"] == 1
    assert summary["success"]["final_completion_ms"] == {"count": 1, "p50": 30, "p95": 30, "p99": 30}
    assert summary["failure"]["request_elapsed_ms"]["p95"] == 50000
    assert summary["failure"]["ttft_missing_count"] == 1


def cost_env(**changes):
    return {"K6_REAL_PROVIDER": "1", "K6_PROVIDER_QUOTA_CONFIRMED": "1",
            "EVAL_MAX_COST_USD": "1", "K6_MAX_COST_USD": "6",
            "K6_ESTIMATED_COST_PER_STREAM_USD": ".01", **changes}


def test_cost_guard_counts_both_streams_and_does_not_claim_a_route():
    report = k6_manifest(cost_env())
    assert report["load"]["max_rag_stream_requests"] == 300
    assert report["load"]["max_agent_stream_requests"] == 300
    assert report["load"]["max_total_stream_requests"] == 600
    assert report["cost"]["estimated_upper_usd"] == 6
    with pytest.raises(ValueError, match="RAG \\+ Agent"):
        k6_manifest(cost_env(K6_MAX_COST_USD="3"))
    assert k6_manifest({"K6_REAL_PROVIDER": "0"})["provider_evidence"]["verification"] == "unverified"
    assert report["authentication"]["strategy"] == "per_vu"
    assert report["load"]["profile_kind"] == "sustained_30m"
    assert report["load"]["sustained_gates_required"] is True


@pytest.mark.parametrize("key,value", [
    ("K6_MAX_STREAM_CALLS_PER_VU", "-1"), ("K6_STREAM_VUS", "1.5"),
    ("K6_ESTIMATED_COST_PER_STREAM_USD", "nan"), ("K6_MAX_COST_USD", "inf"),
])
def test_invalid_cost_or_load_cannot_bypass_guard(key, value):
    with pytest.raises(ValueError):
        k6_manifest(cost_env(**{key: value}))


def test_short_profiles_require_scope_and_never_claim_sustained_load():
    with pytest.raises(ValueError, match="explicit K6_RUN_SCOPE"):
        k6_manifest({"K6_DURATION": "1s", "K6_ALLOW_SHORT_PROFILE": "1"})
    report = k6_manifest({
        "K6_DURATION": "1s", "K6_ALLOW_SHORT_PROFILE": "1",
        "K6_RUN_SCOPE": "controlled_loopback_fixture", "K6_REQUIRE_SUSTAINED_LOAD": "1",
        "K6_AUTH_STRATEGY": "per_request",
    })
    assert report["load"]["profile_kind"] == "short_smoke"
    assert report["load"]["sustained_load_required"] is False
    assert report["load"]["sustained_gates_required"] is True
    assert report["authentication"]["strategy"] == "per_request"
    for key, value in (("K6_AUTH_STRATEGY", "shared"), ("K6_REQUIRE_SUSTAINED_LOAD", "maybe"),
                       ("K6_HTTP_DEBUG", "full")):
        with pytest.raises(ValueError, match=key):
            k6_manifest({key: value})


def test_runtime_evidence_is_allowlisted_and_not_independent_route_proof(tmp_path):
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps({"runtime_settings": {
        "llm_provider": "fixture", "llm_model": "synthetic", "enable_verifier": True,
        "llm_api_key": "secret", "llm_base_url": "https://secret.invalid", "raw_prompt": "private",
    }}))
    evidence = runtime_evidence(str(path))
    assert evidence["runtime_settings"] == {
        "llm_provider": "fixture", "llm_model": "synthetic", "enable_verifier": True,
    }
    assert evidence["verification"] == "operator_supplied_not_independently_verified"
    assert "secret" not in json.dumps(evidence) and "private" not in json.dumps(evidence)


def test_fixture_cli_writes_explicit_local_report(tmp_path, capsys):
    output = tmp_path / "measurement.json"
    assert main(["--fixture", "--output", str(output)]) == 0
    report = json.loads(Path(output).read_text())
    assert report["scope"] == "controlled_loopback_fixture"
    assert report["provider_evidence"]["external_provider_calls"] == 0
    assert report["summary"]["rag"]["attempted"] == 9
    assert report["summary"]["agent"]["attempted"] == 6
    assert all(row["expectation_met"] for row in report["results"])
    assert "p95_latency_ms" not in report
    capsys.readouterr()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,ok,outcome", [
    ("grounded", True, "answer"),
    ("no_context", True, "refusal"),
    ("no_relevant_context", True, "refusal"),
    ("verifier_unavailable", False, "verification_failure"),
])
async def test_terminal_delivery_is_separate_from_protocol_completion(reason, ok, outcome):
    events = fixture_events("rag")
    events[-1].update(verification_status="supported" if outcome == "answer" else "unsupported", verification_reason=reason)
    if outcome == "refusal":
        events[2]["provisional"] = False
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=encode_fixture("rag", events), headers={"Content-Type": "text/event-stream"}))
    async with httpx.AsyncClient(transport=transport) as client:
        result = await measure_stream(client, url="http://fixture.invalid/chat", kind="rag", token="synthetic", question="synthetic")
    assert result["ok"] is ok and result["protocol_complete"] is True
    assert result["delivery_outcome"] == outcome and result["verification_reason"] == reason
    assert result["first_delta_ms"] is not None
    if outcome == "refusal":
        assert result["first_provisional_delta_ms"] is None
    if not ok:
        assert result["reason"] == "infrastructure_error"
        assert result["failure_codes"] == ["verifier_unavailable"]
        assert result["final_completion_ms"] is None and result["observed_done_ms"] is not None


def test_summaries_separate_answer_and_refusal_latency():
    rows = [{"kind": "rag", "ok": True, "reason": "ok", "http_status": 200,
             "first_delta_ms": 1, "first_provisional_delta_ms": None if kind == "refusal" else 1,
             "delivery_outcome": kind, "final_completion_ms": elapsed, "request_elapsed_ms": elapsed + 1}
            for kind, elapsed in (("answer", 30000), ("refusal", 100))]
    summary = summarize(rows)["rag"]
    assert summary["latency_by_delivery"]["answer"]["final_completion_ms"]["p95"] == 30000
    assert summary["latency_by_delivery"]["refusal"]["final_completion_ms"]["p95"] == 100


def run_k6_fixture(tmp_path, *, handler=FixtureHandler, **overrides):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.fixture_lock = threading.Lock()
    server.login_requests = 0
    server.document_requests = 0
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    env = {
        "PATH": os.environ["PATH"], "K6_BASE_URL": f"http://127.0.0.1:{server.server_port}",
        "K6_EMAIL": "synthetic@fixture.invalid", "K6_PASSWORD": "synthetic-password",
        "K6_KB_ID": FIXTURE_KB, "K6_DURATION": "1s", "K6_ALLOW_SHORT_PROFILE": "1",
        "K6_REAL_PROVIDER": "0", "K6_LOGIN_VUS": "1", "K6_STREAM_VUS": "1",
        "K6_RUN_SCOPE": "controlled_loopback_fixture",
        "K6_READONLY_RPS": "1", "K6_READONLY_PREALLOCATED_VUS": "1", "K6_READONLY_MAX_VUS": "1",
        "K6_MAX_STREAM_CALLS_PER_VU": "1", "K6_REPORT_DIR": str(tmp_path),
        "K6_RAG_QUESTION": "fixture:success", "K6_READ_QUESTION": "fixture:success",
        "PYTHONDONTWRITEBYTECODE": "1", **overrides,
    }
    try:
        result = subprocess.run(["bash", str(ROOT / "infra/scripts/run-k6.sh")], env=env,
                                capture_output=True, text=True, timeout=25)
        reports = list(tmp_path.glob("*.flows.json"))
        report = json.loads(reports[0].read_text()) if reports else None
        return result, report
    finally:
        server.shutdown()
        server.server_close()


class MissingTokenHandler(FixtureHandler):
    def do_POST(self):
        if self.path == "/api/v1/auth/login":
            with self.server.fixture_lock:
                self.server.login_requests += 1
                count = self.server.login_requests
            # The three scenarios can all start successfully. Later HTTP-200
            # failures must still fail acceptance and count skipped operations.
            if count > 3:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"detail":"synthetic missing-token regression"}')
                return
        super().do_POST()


class HtmlDocumentsHandler(FixtureHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<html>synthetic upstream maintenance</html>")


class ExpiredTokenHandler(FixtureHandler):
    def do_GET(self):
        with self.server.fixture_lock:
            self.server.document_requests += 1
            count = self.server.document_requests
        if count == 1:
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"detail":"synthetic expired token"}')
            return
        super().do_GET()


class SlowDocumentsHandler(FixtureHandler):
    def do_GET(self):
        time.sleep(.15)
        super().do_GET()


class HttpStatusFailureHandler(FixtureHandler):
    reject_login = False

    def fail(self, status):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"detail":{"code":"synthetic_http_failure"}}')

    def do_GET(self):
        self.fail(500)

    def do_POST(self):
        if self.path == "/api/v1/auth/login" and not self.reject_login:
            super().do_POST()
            return
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.fail(403 if self.path.endswith("/chat") else 500)


class InterruptedBodyHandler(FixtureHandler):
    def do_POST(self):
        if self.path == "/api/v1/auth/login":
            super().do_POST()
            return
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        kind = "agent" if self.path.endswith("/agent-runs") else "rag"
        body = encode_fixture(kind, fixture_events(kind)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body) + 100))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True  # A valid done does not repair truncated HTTP framing.


@pytest.mark.skipif(shutil.which("k6") is None, reason="optional local k6 binary unavailable")
def test_http_200_login_failures_and_auth_skips_fail_acceptance(tmp_path):
    result, report = run_k6_fixture(
        tmp_path, handler=MissingTokenHandler, K6_PROFILE_DURATION="2s",
        K6_AUTH_STRATEGY="per_request",
    )
    assert result.returncode == 99, result.stderr
    login = report["flows"]["login"]
    readonly = report["flows"]["readonly_api"]
    assert login["succeeded"] == 3 and login["failed"] > 0
    assert login["http_status_counts"]["200"] == login["http_attempted"]
    assert readonly["skipped_login_failed"] > 0
    assert readonly["logical_operations"] == readonly["http_attempted"] + readonly["skipped_login_failed"]
    assert readonly["success_rate_per_logical_operation"] < 1


@pytest.mark.skipif(shutil.which("k6") is None, reason="optional local k6 binary unavailable")
def test_http_200_html_document_list_fails_acceptance(tmp_path):
    result, report = run_k6_fixture(tmp_path, handler=HtmlDocumentsHandler)
    assert result.returncode == 99, result.stderr
    readonly = report["flows"]["readonly_api"]
    assert readonly["succeeded"] == 0
    assert readonly["failed"] == readonly["http_attempted"] > 0
    assert readonly["failure_reasons"]["invalid_response"] == readonly["failed"]


@pytest.mark.skipif(shutil.which("k6") is None, reason="optional local k6 binary unavailable")
@pytest.mark.parametrize("strategy", ["per_vu", "per_request", "preauthenticated"])
def test_auth_strategy_is_recorded_and_cached_per_vu(tmp_path, strategy):
    result, report = run_k6_fixture(tmp_path, K6_PROFILE_DURATION="2s", K6_AUTH_STRATEGY=strategy)
    assert result.returncode == 0, result.stderr
    assert report["authentication"]["strategy"] == strategy
    assert report["run_manifest"]["authentication"]["strategy"] == strategy
    assert report["authentication"]["transport"] == "bearer_only"
    assert report["run_manifest"]["authentication"]["cookie_jar"] == "isolated_per_http_request"
    # The login fixture sets auth + CSRF cookies. With cap=1 these are the first
    # POSTs after login, before k6 has an opportunity to reset its default jar.
    for kind in ("rag", "agent"):
        assert report["flows"][kind]["succeeded"] == 1
        assert report["flows"][kind]["http_status_counts"]["403"] == 0
    sources = report["authentication"]["login_requests_by_source"]
    readonly = report["flows"]["readonly_api"]
    assert readonly["http_attempted"] >= 2
    expected_logins = {"per_vu": 1, "per_request": readonly["logical_operations"],
                       "preauthenticated": 0}
    assert sources["readonly_api"] == expected_logins[strategy]
    assert sources["setup"] == int(strategy == "preauthenticated")
    assert sources["rag_and_agent_read"] == int(strategy != "preauthenticated")
    assert sources["login_users"] >= 2  # The login-pressure scenario never caches.
    assert report["load_validity"]["profile_kind"] == "short_smoke"
    assert report["load_validity"]["declared_scope"] == "controlled_loopback_fixture"
    assert report["load_validity"]["sustained_load_completed"] is False


@pytest.mark.skipif(shutil.which("k6") is None, reason="optional local k6 binary unavailable")
@pytest.mark.parametrize("reject_login", [False, True])
def test_actual_k6_http_error_codes_keep_status_classification(tmp_path, reject_login):
    handler = type("StatusFailureFixture", (HttpStatusFailureHandler,), {"reject_login": reject_login})
    result, report = run_k6_fixture(tmp_path, handler=handler)
    assert result.returncode == 99, result.stderr
    expected = {"login": (500, "infrastructure_error")} if reject_login else {
        "rag": (403, "permission_denied"),
        "agent": (500, "infrastructure_error"),
        "readonly_api": (500, "infrastructure_error"),
    }
    for flow, (status, reason) in expected.items():
        counts = report["flows"][flow]
        assert counts["http_status_counts"][str(status)] == counts["failed"] > 0
        assert counts["failure_reasons"][reason] == counts["failed"]
        assert counts["failure_reasons"]["transport_error"] == 0


@pytest.mark.skipif(shutil.which("k6") is None, reason="optional local k6 binary unavailable")
def test_actual_k6_interrupted_http_200_is_failure_even_with_done(tmp_path):
    result, report = run_k6_fixture(tmp_path, handler=InterruptedBodyHandler)
    assert result.returncode == 99, result.stderr
    for kind in ("rag", "agent"):
        counts = report["flows"][kind]
        # k6 may discard the received 200 status when HTTP body framing fails;
        # other client versions retain it. Both must remain transport failures.
        assert counts["http_status_counts"]["0"] + counts["http_status_counts"]["200"] == 1
        assert counts["http_attempted"] == 1
        assert counts["succeeded"] == 0 and counts["failed"] == 1
        assert counts["failure_reasons"]["transport_error"] == 1


@pytest.mark.skipif(shutil.which("k6") is None, reason="optional local k6 binary unavailable")
@pytest.mark.parametrize("strategy", ["per_vu", "preauthenticated"])
def test_401_counts_as_failure_then_next_iteration_reauthenticates(tmp_path, strategy):
    result, report = run_k6_fixture(tmp_path, handler=ExpiredTokenHandler, K6_PROFILE_DURATION="2s",
                                    K6_AUTH_STRATEGY=strategy)
    assert result.returncode == 99, result.stderr
    readonly = report["flows"]["readonly_api"]
    assert readonly["failed"] == readonly["http_status_counts"]["401"] == 1
    assert readonly["succeeded"] >= 1
    assert readonly["http_attempted"] == readonly["logical_operations"]  # No hidden retry.
    assert report["authentication"]["login_requests_by_source"]["readonly_api"] == (
        1 if strategy == "preauthenticated" else 2
    )


@pytest.mark.skipif(shutil.which("k6") is None, reason="optional local k6 binary unavailable")
def test_explicit_sustained_gate_rejects_cap_exhaustion_on_short_fixture(tmp_path):
    result, report = run_k6_fixture(tmp_path, K6_REQUIRE_SUSTAINED_LOAD="1")
    assert result.returncode == 99, result.stderr
    assert report["actual"]["cap_sleep_iterations"] > 0
    assert report["load_validity"]["sustained_gates_required"] is True
    assert report["load_validity"]["sustained_gates_passed"] is False
    assert report["load_validity"]["sustained_load_completed"] is False


@pytest.mark.skipif(shutil.which("k6") is None, reason="optional local k6 binary unavailable")
def test_sustained_gate_rejects_dropped_iterations(tmp_path):
    result, report = run_k6_fixture(
        tmp_path, handler=SlowDocumentsHandler, K6_PROFILE_DURATION="2s",
        K6_READONLY_RPS="20", K6_MAX_STREAM_CALLS_PER_VU="1000",
        K6_REQUIRE_SUSTAINED_LOAD="1",
    )
    assert result.returncode == 99, result.stderr
    assert report["actual"]["cap_sleep_iterations"] == 0
    assert report["actual"]["scenarios"]["readonly_api"]["dropped_iterations"] > 0
    assert report["load_validity"]["sustained_gates_passed"] is False


@pytest.mark.skipif(shutil.which("k6") is None, reason="optional local k6 binary unavailable")
def test_runner_rejects_http_debug_without_echoing_its_value(tmp_path):
    secret_marker = "synthetic-debug-secret-marker"
    result, report = run_k6_fixture(tmp_path, K6_HTTP_DEBUG=secret_marker)
    assert result.returncode != 0 and report is None
    assert "K6_HTTP_DEBUG" in result.stderr
    assert secret_marker not in result.stdout + result.stderr
    assert "synthetic-password" not in result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("k6") is None, reason="optional local k6 binary unavailable")
def test_runner_clears_disabled_http_debug_before_k6_process(tmp_path):
    real_k6 = shutil.which("k6")
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    wrapper = binary_dir / "k6"
    wrapper.write_text(
        '#!/bin/sh\n[ -z "${K6_HTTP_DEBUG+x}" ] || exit 73\n'
        f"exec {shlex.quote(real_k6)} \"$@\"\n"
    )
    wrapper.chmod(0o755)
    result, report = run_k6_fixture(
        tmp_path, K6_HTTP_DEBUG="false", PATH=f"{binary_dir}{os.pathsep}{os.environ['PATH']}",
    )
    assert result.returncode == 0, result.stderr
    assert report["authentication"]["http_debug_logging"] == "disabled"
    assert "synthetic-password" not in result.stdout + result.stderr
    assert "synthetic-fixture-token" not in result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("k6") is None, reason="optional local k6 binary unavailable")
@pytest.mark.parametrize("rag_case,agent_case,exit_code", [
    ("success", "success", 0), ("error", "disconnect", 99),
])
def test_k6_runner_preserves_scenarios_and_failure_denominators(
    tmp_path, rag_case, agent_case, exit_code,
):
    server, base_url = start_fixture()
    # No inherited K6 cloud/output/proxy settings; the runner disables telemetry.
    env = {
        "PATH": os.environ["PATH"], "K6_BASE_URL": base_url,
        "K6_EMAIL": "synthetic@fixture.invalid", "K6_PASSWORD": "synthetic",
        "K6_KB_ID": FIXTURE_KB, "K6_DURATION": "1s", "K6_ALLOW_SHORT_PROFILE": "1",
        "K6_REAL_PROVIDER": "0", "K6_LOGIN_VUS": "1", "K6_STREAM_VUS": "1",
        "K6_RUN_SCOPE": "controlled_loopback_fixture",
        "K6_READONLY_RPS": "1", "K6_READONLY_PREALLOCATED_VUS": "1", "K6_READONLY_MAX_VUS": "1",
        "K6_MAX_STREAM_CALLS_PER_VU": "1", "K6_REPORT_DIR": str(tmp_path),
        "K6_RAG_QUESTION": f"fixture:{rag_case}", "K6_READ_QUESTION": f"fixture:{agent_case}",
    }
    try:
        result = subprocess.run(["bash", str(ROOT / "infra/scripts/run-k6.sh")], env=env,
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == exit_code, result.stderr
        report = json.loads(next(tmp_path.glob("*.flows.json")).read_text())
        assert len(report["configured_load"]) == 3  # K6_DURATION must not replace these.
        assert report["run_manifest"]["load"]["max_total_stream_requests"] == 2
        for kind in ("rag", "agent"):
            flow = report["flows"][kind]
            assert flow["http_attempted"] == flow["logical_operations"] == 1
            assert flow["http_status_counts"]["200"] == 1
            assert flow["succeeded"] == int(exit_code == 0)
            assert flow["failed"] == int(exit_code != 0)
            assert flow["unfinished_http_requests"] == 0
        if exit_code:
            assert report["flows"]["rag"]["failure_reasons"]["infrastructure_error"] == 1
            assert report["flows"]["agent"]["failure_reasons"]["missing_done"] == 1
            assert report["flows"]["rag"]["success_duration_seconds"] is None
            assert report["flows"]["rag"]["failure_duration_seconds"]["p(95)"] > 0
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_agent_answer_delta_identity_timing_and_correction():
    events = fixture_events("agent")
    events[1]["steps"][0]["tool"] = "search_knowledge"
    events[2]["step"]["tool"] = "search_knowledge"
    step_id = events[1]["steps"][0]["id"]
    run_id = events[0]["run_id"]
    events[2:2] = [
        {"type": "delta", "run_id": run_id, "step_id": step_id,
         "delta": "draft", "provisional": True},
        {"type": "correction_start", "run_id": run_id, "step_id": step_id,
         "reason": "coverage_incomplete"},
        {"type": "delta", "run_id": run_id, "step_id": step_id,
         "delta": "verified", "provisional": False},
    ]
    assert validate(encode_fixture("agent", events), "agent") == "ok"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, text=encode_fixture("agent", events), headers={"Content-Type": "text/event-stream"}
    ))) as client:
        result = await measure_stream(client, url="http://fixture.invalid/agent", kind="agent",
                                      token="synthetic", question="fixture")
    assert result["ok"]
    assert result["first_delta_ms"] is not None
    assert result["first_provisional_delta_ms"] == result["first_delta_ms"]
    assert result["first_delta_ms"] < result["final_completion_ms"]
    events[2]["step_id"] = IDENTITIES["other"]
    assert validate(encode_fixture("agent", events), "agent") == "identity_mismatch"
