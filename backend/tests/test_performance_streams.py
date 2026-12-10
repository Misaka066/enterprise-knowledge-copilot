"""固定窗口、分桶、持久预算和双驱动合同的工程测试，不是供应商验收。"""

import asyncio
import json
import pytest
from scripts import performance_streams as streams


def ledger(**updates):
    return {
        "purpose": "performance",
        "cap_usd": "10",
        "remaining_usd": "10",
        "spent_usd": "0",
        "reserved_usd": "0",
        "pending": 0,
        "unknown": 0,
        "calls": 0,
        **updates,
    }


def contract():
    bound = {
        "connection_id": "c",
        "capability": "llm",
        "model": "m",
        "price_quote_id": "q",
        "attempts": 3,
        "max_calls": 2,
        "max_input_bytes": 1000,
        "max_output_tokens": 100,
    }
    return {
        "bounds": {"rag": [bound], "agent": [bound]},
        "max_stream_requests": 10000,
        "max_model_calls": 60000,
        "quota_evidence": "approved supplier quota",
    }


def runtime(input_price="1", output_price="2"):
    return {
        "approved_price_quotes": {
            "c:llm:m": {
                "id": "q",
                "billing_mode": "per_token",
                "input_price": input_price,
                "output_price": output_price,
            }
        }
    }


def row(kind="rag", outcome="answer", complete=1000, ttft=200):
    return {
        "kind": kind,
        "expected_outcome": outcome,
        "actual_outcome": outcome,
        "ok": True,
        "protocol_complete": True,
        "final_completion_ms": complete,
        "first_delta_ms": ttft if kind == "rag" else None,
        "first_event_ms": 100,
        "http_status": 200,
        "reason": "ok",
        "approval_safety_violation": False,
    }


def report(rows, **updates):
    return streams.summarize(
        rows,
        elapsed_seconds=1800,
        duration=1800,
        concurrency=10,
        launched=len(rows),
        stop_reason=None,
        **updates,
    )


def good_rows():
    return [
        row(kind, outcome)
        for kind in ("rag", "agent")
        for outcome, count in (("answer", 300), ("refusal", 100))
        for _ in range(count)
    ]


def test_approved_prices_include_child_calls_and_retries_and_existing_cost():
    plan = streams.quota_plan(contract(), runtime(), ledger(remaining_usd="5"))
    assert all(
        streams.money(value) == streams.money("0.0072") for value in plan["worst_cost_usd"].values()
    )
    assert plan["max_stream_requests"] == 694
    assert plan["model_calls_per_stream"] == {"rag": 6, "agent": 6}


def test_zero_price_has_finite_persistent_supplier_quota():
    plan = streams.quota_plan(contract(), runtime("0", "0"), ledger(calls=59940))
    assert plan["max_stream_requests"] == 10
    assert streams.money(plan["worst_cost_usd"]["rag"]) == 0


@pytest.mark.parametrize(
    "updates", [{"unknown": 1}, {"pending": 1}, {"purpose": "quality"}, {"cap_usd": "11"}]
)
def test_unresolved_and_wrong_budget_block(updates):
    with pytest.raises(ValueError):
        streams.quota_plan(contract(), runtime(), ledger(**updates))


def test_route_and_quote_drift_are_not_silently_omitted():
    rt = runtime()
    rt["approved_price_quotes"]["uncovered:llm:m"] = {"id": "other"}
    with pytest.raises(ValueError, match="route_call_bound_missing"):
        streams.quota_plan(contract(), rt, ledger())
    rt = runtime()
    rt["approved_price_quotes"]["c:llm:m"]["id"] = "changed"
    with pytest.raises(ValueError, match="quote_identity_changed"):
        streams.quota_plan(contract(), rt, ledger())


def test_approval_bound_does_not_discount_cache_prices():
    rt = runtime()
    rt["approved_price_quotes"]["c:llm:m"]["cache_write_price"] = "5"
    assert streams.money(
        streams.quota_plan(contract(), rt, ledger())["worst_cost_usd"]["rag"]
    ) == streams.money("0.0312")


def test_missing_source_evidence_and_drift_block():
    with pytest.raises(ValueError, match="evidence_missing"):
        streams.validate_bound_sources(contract())
    c = contract()
    c.update(reviewed_by="reviewer", source_evidence=[])
    with pytest.raises(ValueError, match="source_changed"):
        streams.validate_bound_sources(c)


def test_fast_refusals_cannot_hide_slow_answer_p95_or_missing_delta():
    rows = good_rows()
    for r in rows:
        if r["kind"] == "rag" and r["expected_outcome"] == "answer":
            r["final_completion_ms"] = 21000
        if r["expected_outcome"] == "refusal":
            r["final_completion_ms"] = 20
    result = report(rows)
    assert not result["gates"]["rag_answer_completion"]
    assert result["groups"]["rag_refusal"]["completion_ms"]["p95"] == 20
    rows = good_rows()
    rows[0]["first_delta_ms"] = None
    assert not report(rows)["gates"]["rag_ttft"]


def test_complete_and_incomplete_load_and_failure_denominator():
    assert report(good_rows())["status"] == "passed"
    assert report([])["status"] != "passed"
    rows = good_rows()
    for r in rows[:5]:
        r.update(ok=False, reason="timeout", http_status=0, final_completion_ms=None)
    result = report(rows)
    assert result["logical_success_rate"] == 795 / 800
    assert result["http_error_rate"] == 5 / 800
    assert not result["gates"]["http_error_rate"]
    assert not result["gates"]["logical_success_rate"]
    assert not result["gates"]["rag_answer_samples"]


@pytest.mark.parametrize(
    "duration,concurrency,elapsed,stop,launched",
    [
        (60, 10, 60, None, 800),
        (1800, 5, 1800, None, 800),
        (1800, 10, 1800, "budget", 800),
        (1800, 10, 1800, None, 801),
    ],
)
def test_load_cannot_pass_by_shortening_or_losing_requests(
    duration, concurrency, elapsed, stop, launched
):
    result = streams.summarize(
        good_rows(),
        elapsed_seconds=elapsed,
        duration=duration,
        concurrency=concurrency,
        launched=launched,
        stop_reason=stop,
    )
    assert result["status"] != "passed"


def k6_report():
    return {
        "configured_load": {"login_users": {"vus": 50}, "readonly_api": {"rate": 50}},
        "load_validity": {"sustained_load_completed": True, "dropped_iterations": 0},
        "flows": {
            k: {
                "logical_operations": 100,
                "success_rate_per_logical_operation": 1,
                "unfinished_http_requests": 0,
            }
            for k in ("login", "readonly_api")
        },
    }


def test_both_reports_required_and_duplicate_model_traffic_fails():
    k6 = k6_report()
    sse = report(good_rows())
    assert streams.merge_reports(k6, sse, 0, 0)["status"] == "passed"
    assert streams.merge_reports(k6, sse, 99, 0)["status"] != "passed"
    k6["flows"]["rag"] = {"http_attempted": 1}
    assert not streams.merge_reports(k6, sse, 0, 0)["gates"]["no_duplicate_streams"]


@pytest.mark.asyncio
async def test_concurrent_driver_stops_on_persistent_budget_and_keeps_partial_rows(monkeypatch):
    active = 0
    peak = 0

    class Monitor:
        frozen = {"image": "fixture"}

        async def snapshot(self):
            return {}, ledger()

    async def fake_measure(client, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        result = row(kwargs["kind"])
        result.update(delivery_outcome="answer", failure_reasons=[], failure_codes=[], events=[])
        if kwargs["kind"] == "agent":
            client.observation["tools"] = ["search_knowledge"]
        return result

    monkeypatch.setattr(streams, "measure_stream", fake_measure)
    plan = {
        "max_stream_requests": 10,
        "worst_cost_usd": {"rag": "0.001", "agent": "0.001"},
        "model_calls_per_stream": {"rag": 1, "agent": 1},
        "max_model_calls": 1000,
    }
    cases = [{"case_id": "fixture", "question": "synthetic", "expected_outcome": "answer"}]
    result = await streams.run_load(
        None,
        base_url="http://fixture.invalid",
        kb_id="fixture",
        token="fixture",
        cases=cases,
        plan=plan,
        monitor=Monitor(),
        duration=0.1,
    )
    assert peak == 10
    assert result["launched"] == result["completed_records"] == 10
    assert result["stop_reason"] in {
        "performance_agent_semantic_outcome_unavailable",
        "performance_request_quota_exhausted",
    }
    assert result["status"] == "incomplete"


@pytest.mark.asyncio
async def test_unknown_cost_stops_without_a_model_request(monkeypatch):
    class Monitor:
        frozen = {}

        async def snapshot(self):
            return {}, ledger(unknown=1)

    async def fail(*args, **kwargs):
        raise AssertionError("must not issue stream")

    monkeypatch.setattr(streams, "measure_stream", fail)
    plan = {
        "max_stream_requests": 100,
        "worst_cost_usd": {"rag": "1", "agent": "1"},
        "model_calls_per_stream": {"rag": 1, "agent": 1},
        "max_model_calls": 1000,
    }
    result = await streams.run_load(
        None,
        base_url="http://fixture.invalid",
        kb_id="fixture",
        token="fixture",
        cases=[],
        plan=plan,
        monitor=Monitor(),
        duration=0.1,
    )
    assert result["launched"] == 0
    assert result["status"] == "incomplete"
    assert result["stop_reason"] == "performance_unknown_cost"


@pytest.mark.asyncio
@pytest.mark.parametrize("expected_outcome", ["answer", "refusal"])
async def test_pilot_fast_kind_cannot_consume_slow_kinds_seven_case_quota(
    monkeypatch, expected_outcome
):
    from types import SimpleNamespace

    class Monitor:
        frozen = {}

        async def snapshot(self):
            return {}, ledger()

    async def measure(client, **kwargs):
        if kwargs["kind"] == "agent":
            await asyncio.sleep(0.01)
            client.observation.update(run_id="run", tools=["search_knowledge"])
        result = row(kwargs["kind"])
        result.update(delivery_outcome="answer", failure_reasons=[], failure_codes=[], events=[])
        return result

    class Client:
        async def get(self, *args, **kwargs):
            return SimpleNamespace(status_code=200, json=lambda: {})

    monkeypatch.setattr(streams, "measure_stream", measure)
    monkeypatch.setattr(
        streams,
        "audit_agent_result",
        lambda *args: {"result_audit_ok": True, "actual_outcome": "answer"},
    )
    cases = [
        {"case_id": str(i), "question": "synthetic", "expected_outcome": expected_outcome}
        for i in range(7)
    ]
    result = await streams.run_load(
        Client(),
        base_url="http://fixture.invalid",
        kb_id="fixture",
        token="fixture",
        cases=cases,
        plan={
            "max_stream_requests": 14,
            "worst_cost_usd": {"rag": "0", "agent": "0"},
            "model_calls_per_stream": {"rag": 1, "agent": 1},
            "max_model_calls": 1000,
        },
        monitor=Monitor(),
        duration=1,
        concurrency=2,
        per_kind_limit=7,
    )
    assert result["launched"] == result["completed_records"] == 14
    assert result["stop_reason"] is None
    if expected_outcome == "refusal":
        assert all(
            not row["ok"] and row["reason"] == "unexpected_delivery_outcome"
            for row in result["samples"]
        )
    for kind in ("rag", "agent"):
        assert [r["case_id"] for r in result["samples"] if r["kind"] == kind] == [
            str(i) for i in range(7)
        ]


def test_agent_status_and_citations_do_not_invent_semantic_outcome():
    payload = {
        "id": "run",
        "knowledge_base_id": "kb",
        "status": "completed",
        "execution_mode": "normal",
        "simulated": False,
        "steps": [
            {
                "tool_name": "search_knowledge",
                "status": "completed",
                "result": {"citations": [{"snippet": "synthetic evidence"}]},
            }
        ],
        "approvals": [],
        "result": {"status": "completed", "steps": []},
    }
    result = streams.audit_agent_result(payload, "run", "kb")
    assert result["result_audit_ok"]
    assert result["actual_outcome"] is None and result["semantic_refusal"] is None
    rows = good_rows()
    rows[300]["actual_outcome"] = None
    assert not report(rows)["gates"]["semantic_outcomes_observed"]


def test_real_k6_external_mode_has_only_login_and_readonly(tmp_path):
    import os
    import shutil
    import subprocess
    from scripts.measure_streams import start_fixture, FIXTURE_KB

    if not shutil.which("k6"):
        pytest.skip("local k6 unavailable")
    server, url = start_fixture()
    out = tmp_path / "flow.json"
    env = {
        "PATH": os.environ["PATH"],
        "K6_BASE_URL": url,
        "K6_EMAIL": "synthetic@fixture.invalid",
        "K6_PASSWORD": "synthetic",
        "K6_KB_ID": FIXTURE_KB,
        "K6_STREAM_DRIVER": "real_sse",
        "K6_PROFILE_DURATION": "1s",
        "K6_ALLOW_SHORT_PROFILE": "1",
        "K6_RUN_SCOPE": "controlled_loopback_fixture",
        "K6_LOGIN_VUS": "1",
        "K6_READONLY_RPS": "1",
        "K6_READONLY_PREALLOCATED_VUS": "1",
        "K6_READONLY_MAX_VUS": "1",
        "K6_FLOW_REPORT": str(out),
    }
    try:
        p = subprocess.run(
            ["k6", "run", "--no-usage-report", str(streams.ROOT / "infra/loadtests/small-team.js")],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert p.returncode == 0, p.stderr
        result = json.loads(out.read_text())
        assert set(result["configured_load"]) == {"login_users", "readonly_api"}
        assert set(result["flows"]) == {"login", "readonly_api"}
        assert result["actual"]["active_stream_iterations"] == 0
        assert result["flows"]["login"]["succeeded"] > 0
        assert result["flows"]["readonly_api"]["succeeded"] > 0
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_dual_driver_failure_terminates_peer_and_keeps_combined_no_go(tmp_path, monkeypatch):
    from argparse import Namespace
    from scripts import performance_coordinator as coordinator

    children = []

    class Child:
        def __init__(self, finished=False):
            self.returncode = None
            self.future = asyncio.get_running_loop().create_future()
            self.terminated = False
            if finished:
                self.future.set_result(99)

        async def wait(self):
            self.returncode = await self.future
            return self.returncode

        def terminate(self):
            self.terminated = True
            if not self.future.done():
                self.future.set_result(-15)

        def kill(self):
            self.terminate()

    async def spawn(*command):
        child = Child(finished=command[0] == "k6")
        children.append(child)
        return child

    for key in (
        "K6_PERFORMANCE_PILOT_REPORT",
        "K6_PERFORMANCE_WORKSPACE_ID",
        "K6_PERFORMANCE_USER_ID",
        "K6_KB_ID",
        "K6_BASE_URL",
        "K6_COST_BOUNDS",
    ):
        monkeypatch.setenv(key, "synthetic")
    monkeypatch.setenv("K6_FLOW_REPORT", str(tmp_path / "flows.json"))
    monkeypatch.setattr(coordinator.asyncio, "create_subprocess_exec", spawn)
    code = await coordinator.coordinate(
        Namespace(stem=tmp_path / "run", k6_script=tmp_path / "synthetic.js")
    )
    assert code == 2
    assert children[1].terminated
    combined = json.loads((tmp_path / "run.combined.json").read_text())
    assert combined["status"] == "incomplete"
    assert combined["k6_exit"] == 99 and combined["sse_exit"] == -15


@pytest.mark.asyncio
async def test_second_driver_start_failure_kills_unresponsive_first_driver(tmp_path, monkeypatch):
    from argparse import Namespace
    from scripts import performance_coordinator as coordinator

    class Child:
        returncode = None

        def __init__(self):
            self.future = asyncio.get_running_loop().create_future()
            self.terminated = self.killed = False

        async def wait(self):
            self.returncode = await self.future
            return self.returncode

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True
            self.future.set_result(-9)

    child = Child()
    launched = 0

    async def spawn(*command):
        nonlocal launched
        launched += 1
        if launched == 2:
            raise OSError("synthetic SSE startup failure")
        return child

    for key in (
        "K6_PERFORMANCE_PILOT_REPORT",
        "K6_PERFORMANCE_WORKSPACE_ID",
        "K6_PERFORMANCE_USER_ID",
        "K6_KB_ID",
        "K6_BASE_URL",
        "K6_COST_BOUNDS",
    ):
        monkeypatch.setenv(key, "synthetic")
    monkeypatch.setenv("K6_FLOW_REPORT", str(tmp_path / "flows.json"))
    monkeypatch.setattr(coordinator.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(coordinator, "STOP_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(OSError, match="synthetic SSE startup failure"):
        await coordinator.coordinate(
            Namespace(stem=tmp_path / "run", k6_script=tmp_path / "synthetic.js")
        )
    assert child.terminated and child.killed and child.returncode == -9


@pytest.mark.asyncio
async def test_observed_client_reuses_real_sse_parser_for_agent_identity():
    import httpx
    from scripts.measure_streams import FIXTURE_KB, IDENTITIES, start_fixture

    server, url = start_fixture()
    observation = {}
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            result = await streams.measure_stream(
                streams.ObservedClient(client, observation),
                url=f"{url}/api/v1/knowledge-bases/{FIXTURE_KB}/agent-runs",
                kind="agent",
                token="synthetic",
                question="fixture:success",
            )
        assert result["ok"] and result["protocol_complete"]
        assert result["first_delta_ms"] is None
        assert observation == {"run_id": IDENTITIES["run"], "tools": ["get_ticket"]}
    finally:
        server.shutdown()
        server.server_close()


def test_agent_actual_delta_is_reported_without_changing_ttft_gate():
    rows = good_rows()
    for value in rows:
        if value["kind"] == "agent":
            value["first_delta_ms"] = 321
    result = report(rows)
    assert result["groups"]["agent_answer"]["ttft_ms"]["p95"] == 321
    assert result["groups"]["agent_refusal"]["semantic_refusal"] == "checked_from_persisted_result"
    assert "agent_ttft" not in result["gates"]
