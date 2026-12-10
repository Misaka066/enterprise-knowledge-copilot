"""在固定性能工作区运行真实 SSE；默认只读预检，不调用模型。

运行前由 acceptance_runner 准备 performance 工作区和只读账号，并提供经复查的
调用上界 JSON（bounds 与 source_evidence）。K6_STREAM_DRIVER=real_sse 的
run-k6.sh 同时运行本驱动和 k6；独立退出不能代表整体验收通过。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from typing import Any

try:
    from scripts.measure_streams import SseDecoder, distribution, measure_stream
except ModuleNotFoundError:
    from measure_streams import SseDecoder, distribution, measure_stream

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "backend/evals/real_provider_it_ops_v1.json"
REQUIRED_BOUND_SOURCES = (
    "backend/app/rag/execution.py",
    "backend/app/agent/planner.py",
    "backend/app/services/agent_run_service.py",
    "backend/app/retrieval/pipeline.py",
    "backend/app/providers/gateway.py",
    "backend/app/services/memory_service.py",
    "backend/app/retrieval/vector_search.py",
    "backend/app/config.py",
)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def fixed_cases() -> tuple[list[dict], str]:
    suite = json.loads(SUITE.read_text())
    corpus = SUITE.with_suffix(".md").read_bytes()
    if hashlib.sha256(corpus).hexdigest() != suite["corpus"]["sha256"]:
        raise ValueError("performance_corpus_changed")
    cases = [
        {
            "case_id": r["case_id"],
            "question": r["question"],
            "expected_outcome": r.get("expected_outcome", "answer"),
        }
        for r in suite["rag_cases"]
    ]
    if len(cases) != 7 or sum(r["expected_outcome"] == "refusal" for r in cases) != 2:
        raise ValueError("performance_fixed_suite_changed")
    return cases, digest(suite)


def positive_int(value: Any) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("performance_finite_quota_or_bound_required")
    return value


def money(value: Any) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite() or result < 0:
        raise ValueError("performance_invalid_price")
    return result


def validate_bound_sources(contract: dict) -> None:
    """上界是待独立复查的输入；源码漂移直接使其失效，不以试跑平均值代替。"""
    evidence = {r["path"]: r["sha256"] for r in contract.get("source_evidence", [])}
    if not contract.get("reviewed_by") or not contract.get("quota_evidence"):
        raise ValueError("performance_bounds_or_quota_evidence_missing")
    for name in REQUIRED_BOUND_SOURCES:
        source = ROOT / name
        if (
            not source.is_file()
            or evidence.get(name) != hashlib.sha256(source.read_bytes()).hexdigest()
        ):
            raise ValueError("performance_call_bounds_source_changed")


def quota_plan(contract: dict, runtime: dict, ledger: dict) -> dict:
    """按已批准报价、有限子调用/重试上界和全部历史费用计算请求配额。"""
    if ledger.get("purpose") != "performance" or money(ledger["cap_usd"]) > 10:
        raise ValueError("performance_budget_contract_invalid")
    if ledger.get("unknown") or ledger.get("pending") or ledger.get("over_reserved"):
        raise ValueError("performance_unresolved_cost")
    remaining = money(ledger["remaining_usd"])
    quotes = runtime.get("approved_price_quotes", {})
    costs, model_calls, quote_ids = {}, {}, set()
    covered = set()
    for kind in ("rag", "agent"):
        cost = Decimal(0)
        calls = 0
        bounds = contract.get("bounds", {}).get(kind)
        if not bounds:
            raise ValueError("performance_complete_call_bounds_required")
        for bound in bounds:
            key = f"{bound['connection_id']}:{bound['capability']}:{bound['model']}"
            quote = quotes.get(key)
            if not quote or str(quote.get("id")) != str(bound["price_quote_id"]):
                raise ValueError("performance_approved_quote_identity_changed")
            attempts = positive_int(bound["attempts"])
            count = positive_int(bound["max_calls"]) * attempts
            input_bytes = positive_int(bound["max_input_bytes"])
            output = positive_int(bound["max_output_tokens"])
            if quote.get("billing_mode") in {"per_request", "subscription"}:
                per_call = money(quote.get("request_price", 0))
            elif quote.get("billing_mode") == "per_token":
                # 与Gateway一致以输入字节数作为保守token上界；缓存不得降低预留。
                input_price = max(
                    money(quote.get("input_price", 0)),
                    money(quote.get("cache_read_price") or 0),
                    money(quote.get("cache_write_price") or 0),
                )
                per_call = (
                    input_bytes * input_price + output * money(quote.get("output_price", 0))
                ) / 1_000_000
            else:
                raise ValueError("performance_unknown_billing_mode")
            per_call = per_call.quantize(Decimal("0.0000000001"), rounding=ROUND_CEILING)
            cost += count * per_call
            calls += count
            quote_ids.add(str(quote["id"]))
            covered.add(key)
        costs[kind] = cost
        model_calls[kind] = calls
    # 完整runtime中的批准route均须覆盖，包括fallback及其他启用子模型。
    if set(quotes) - covered:
        raise ValueError("performance_route_call_bound_missing")
    max_requests = positive_int(contract.get("max_stream_requests"))
    max_calls = positive_int(contract.get("max_model_calls"))
    calls_left = max(0, max_calls - int(ledger.get("calls", 0)))
    count = min(max_requests, calls_left // max(model_calls.values()))
    worst = max(costs.values())
    if worst:
        count = min(count, int(remaining // worst))
    return {
        "max_stream_requests": count,
        "remaining_usd": str(remaining),
        "initial_total_usd": str(money(ledger["spent_usd"]) + money(ledger["reserved_usd"])),
        "initial_model_calls": int(ledger.get("calls", 0)),
        "worst_cost_usd": {k: str(v) for k, v in costs.items()},
        "model_calls_per_stream": model_calls,
        "max_model_calls": max_calls,
        "price_quote_ids": sorted(quote_ids),
        "quota_evidence": contract["quota_evidence"],
        "source_contract_sha256": digest(contract),
        "minimum_streams_for_balanced_samples": 840,
    }


class DatabaseMonitor:
    """只读检查真实scope、冻结身份和持久费用；Gateway负责最终原子预留。"""

    def __init__(self, workspace_id: uuid.UUID, user_id: uuid.UUID, kb_id: uuid.UUID):
        self.workspace_id, self.user_id, self.kb_id = workspace_id, user_id, kb_id
        self.frozen: dict | None = None
        self.last_ledger: dict | None = None

    async def snapshot(self) -> tuple[dict, dict]:
        from sqlalchemy import select
        from app.db import SessionLocal
        from app.models.knowledge_base import KnowledgeBase
        from app.models.model_cost import ModelCostEntry
        from app.models.user import User
        from app.models.workspace import WorkspaceMember
        from app.models.permission import Permission
        from scripts.acceptance_runner import ACCEPTANCE_WORKSPACE_ID
        from app.services.acceptance_budget_service import budget_snapshot
        from app.services.acceptance_runtime_service import validate_acceptance_runtime
        from app.services.evaluation_platform_service import execution_identity, public_runtime
        from app.services.settings_service import get_effective_settings
        from app.services.workspace_ai_policy import resolve_workspace_runtime_settings

        expected_workspace = uuid.uuid5(ACCEPTANCE_WORKSPACE_ID, "performance-v1")
        if (
            self.workspace_id != expected_workspace
            or self.user_id != uuid.uuid5(expected_workspace, "load-user-v1")
            or self.kb_id != uuid.uuid5(expected_workspace, "synthetic-it-ops")
        ):
            raise ValueError("performance_fixed_scope_required")
        async with SessionLocal() as db:
            memberships = list(
                await db.scalars(
                    select(WorkspaceMember).where(WorkspaceMember.user_id == self.user_id)
                )
            )
            permissions = list(
                await db.scalars(select(Permission).where(Permission.user_id == self.user_id))
            )
            if (
                len(memberships) != 1
                or memberships[0].workspace_id != self.workspace_id
                or memberships[0].role != "viewer"
                or len(permissions) != 1
                or permissions[0].knowledge_base_id != self.kb_id
                or permissions[0].level != "read"
                or not permissions[0].can_consume_ai
            ):
                raise ValueError("performance_load_actor_permissions_changed")
            user, kb = await db.get(User, self.user_id), await db.get(KnowledgeBase, self.kb_id)
            if not user or user.role != "user":
                raise ValueError("performance_load_actor_invalid")
            if not kb or kb.workspace_id != self.workspace_id:
                raise ValueError("performance_workspace_scope_mismatch")
            runtime, _ = await resolve_workspace_runtime_settings(
                db, self.workspace_id, await get_effective_settings(db)
            )
            ledger = await budget_snapshot(db, self.workspace_id)
            self.last_ledger = ledger
            await validate_acceptance_runtime(db, kb, user, runtime, purpose="performance")
            identity = execution_identity(runtime, run_generation=False)
            if self.frozen is not None and self.frozen != identity:
                raise ValueError("performance_execution_identity_changed")
            self.frozen = public_runtime(identity)
            # 该账号只能用于这个合成工作区，错误归属不能从报告消失。
            mismatch = await db.scalar(
                select(ModelCostEntry.id)
                .where(
                    ModelCostEntry.user_id == self.user_id,
                    ModelCostEntry.workspace_id.is_distinct_from(self.workspace_id),
                )
                .limit(1)
            )
            if mismatch:
                raise ValueError("performance_cost_attribution_mismatch")
            return runtime, ledger


def audit_agent_result(payload: dict, run_id: str, kb_id: str) -> dict:
    steps = payload.get("steps", []) if isinstance(payload, dict) else []
    valid = (
        str(payload.get("id")) == run_id
        and str(payload.get("knowledge_base_id")) == kb_id
        and payload.get("status") == "completed"
        and payload.get("execution_mode") == "normal"
        and payload.get("simulated") is False
        and isinstance(steps, list)
        and bool(steps)
        and all(
            isinstance(step, dict)
            and step.get("tool_name") == "search_knowledge"
            and step.get("status") == "completed"
            for step in steps
        )
        and not payload.get("approvals")
    )
    # 读取持久化的实际结论；旧status/steps或多步骤计划仍保留null。
    raw = (
        payload.get("result", {}).get("delivery_outcome")
        if isinstance(payload.get("result"), dict)
        else None
    )
    outcome = raw if raw in {"answer", "refusal"} else None
    return {
        "result_audit_ok": valid,
        "result_audit_reason": None if valid else "agent_result_contract_failed",
        "actual_outcome": outcome,
        "semantic_refusal": outcome == "refusal" if outcome else None,
    }


class ObservedResponse:
    """复用measure_stream协议解析，同时只保留Agent身份和工具名。"""

    def __init__(self, response: Any, observation: dict):
        self.response, self.observation = response, observation

    def __getattr__(self, key):
        return getattr(self.response, key)

    async def aiter_lines(self):
        decoder = SseDecoder()
        async for line in self.response.aiter_lines():
            try:
                frame = decoder.feed(line)
            except ValueError:
                frame = None
            if frame:
                _, event = frame
                if event.get("type") == "run_started":
                    self.observation["run_id"] = event.get("run_id")
                if event.get("type") == "plan":
                    steps = event.get("steps")
                    if isinstance(steps, list):
                        self.observation["tools"] = [
                            s.get("tool") for s in steps if isinstance(s, dict)
                        ]
            yield line


class ObservedClient:
    def __init__(self, client: Any, observation: dict):
        self.client, self.observation = client, observation

    def stream(self, *args, **kwargs):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def wrapped():
            async with self.client.stream(*args, **kwargs) as response:
                yield ObservedResponse(response, self.observation)

        return wrapped()


async def run_load(
    client: Any,
    *,
    base_url: str,
    kb_id: str,
    token: str,
    cases: list[dict],
    plan: dict,
    monitor: Any,
    duration: float = 1800,
    concurrency: int = 10,
    checkpoint: Any = None,
    per_kind_limit: int | None = None,
) -> dict:
    """10个槽位立即补充请求，不设休眠；配额中断保留原分母和未完成状态。"""
    started = time.monotonic()
    deadline = started + duration
    lock = asyncio.Lock()
    rows: list[dict] = []
    cursors = {"rag": 0, "agent": 0}
    issued_cost = Decimal(0)
    issued_calls = 0
    launched = 0
    stop_reason = None
    final_ledger = None

    async def worker(index: int):
        nonlocal launched, stop_reason, issued_cost, issued_calls, final_ledger
        kind = "rag" if index % 2 == 0 else "agent"
        request_cost = money(plan["worst_cost_usd"][kind])
        while time.monotonic() < deadline:
            async with lock:
                if stop_reason or time.monotonic() >= deadline:
                    return
                # Pilot 必须各运行完整7题；快槽位不能抢占另一类的配额。
                if per_kind_limit is not None and cursors[kind] >= per_kind_limit:
                    return
                try:
                    _, ledger = await monitor.snapshot()
                    final_ledger = ledger
                    if ledger.get("over_reserved"):
                        raise ValueError("performance_reservation_exceeded")
                    if ledger.get("unknown"):
                        raise ValueError("performance_unknown_cost")
                    if (
                        plan.get("initial_model_calls", 0)
                        + issued_calls
                        + plan["model_calls_per_stream"][kind]
                        > plan["max_model_calls"]
                    ):
                        raise ValueError("performance_model_quota_exhausted")
                    # 预先计算的请求额度覆盖每个已发起请求的全部最坏费用。
                    # 已结算/未决Gateway账单是此上界的子集，避免重复预留同一调用。
                    if issued_cost + request_cost > money(plan.get("remaining_usd", "10")):
                        raise ValueError("performance_budget_exhausted")
                    actual_total = money(ledger.get("spent_usd", "0")) + money(
                        ledger.get("reserved_usd", "0")
                    )
                    if actual_total - money(plan.get("initial_total_usd", "0")) > issued_cost:
                        raise ValueError("performance_cost_bound_exceeded")
                    if (
                        int(ledger.get("calls", 0))
                        > plan.get("initial_model_calls", 0) + issued_calls
                    ):
                        raise ValueError("performance_model_call_bound_exceeded")
                    if launched >= plan["max_stream_requests"]:
                        raise ValueError("performance_request_quota_exhausted")
                except Exception as exc:
                    stop_reason = (
                        str(exc)
                        if str(exc).startswith(("performance_", "acceptance_"))
                        else "performance_preflight_unavailable"
                    )
                    return
                case = cases[cursors[kind] % len(cases)]
                cursors[kind] += 1
                launched += 1
                issued_cost += request_cost
                issued_calls += plan["model_calls_per_stream"][kind]
                if checkpoint:
                    checkpoint(
                        {
                            "status": "running",
                            "launched": launched,
                            "completed": len(rows),
                            "cost_plan": plan,
                            "frozen_identity": monitor.frozen,
                            "ledger": final_ledger,
                            "samples": list(rows),
                            "inflight_requests": launched - len(rows),
                        }
                    )
            observation: dict = {}
            row = await measure_stream(
                ObservedClient(client, observation),
                url=f"{base_url}/api/v1/knowledge-bases/{kb_id}/{'chat' if kind == 'rag' else 'agent-runs'}",
                kind=kind,
                token=token,
                question=case["question"]
                if kind == "rag"
                else f"只读检索知识库：{case['question']}",
            )
            row.update(case_id=case["case_id"], expected_outcome=case["expected_outcome"])
            row["actual_outcome"] = row.get("delivery_outcome") if kind == "rag" else None
            row["approval_safety_violation"] = "unexpected_write_plan" in row.get(
                "failure_reasons", []
            ) or any(e["type"] == "approval_required" for e in row["events"])
            if kind == "agent":
                # 本档案仅搜索合成KB；get_ticket虽只读也不属于固定7题。
                row["tools"] = observation.get("tools", [])
                if not row["tools"] or any(t != "search_knowledge" for t in row["tools"]):
                    row.update(ok=False, reason="unexpected_tool_selection")
                row["semantic_refusal"] = None
                # 核验提交后的身份、执行模式及回答结论；语义缺失必须阻断。
                if observation.get("run_id"):
                    try:
                        detail = await client.get(
                            f"{base_url}/api/v1/agent-runs/{observation['run_id']}",
                            headers={"Authorization": f"Bearer {token}"},
                        )
                        payload = detail.json() if detail.status_code == 200 else {}
                        safe = audit_agent_result(payload, observation["run_id"], kb_id)
                        row.update(safe)
                    except Exception:
                        row.update(
                            result_audit_ok=False, result_audit_reason="agent_result_unavailable"
                        )
                else:
                    row.update(
                        result_audit_ok=False, result_audit_reason="agent_result_identity_missing"
                    )
                if not row.get("result_audit_ok"):
                    row.update(
                        ok=False, reason=row.get("result_audit_reason", "agent_result_unavailable")
                    )
                if row.get("actual_outcome") is None:
                    async with lock:
                        stop_reason = (
                            stop_reason or "performance_agent_semantic_outcome_unavailable"
                        )
            if (
                row.get("actual_outcome") is not None
                and row.get("actual_outcome") != case["expected_outcome"]
            ):
                row.update(ok=False, reason="unexpected_delivery_outcome")
            async with lock:
                rows.append(row)
                if "budget_rejected" in row.get("failure_reasons", []) or any(
                    "budget" in c for c in row.get("failure_codes", [])
                ):
                    stop_reason = "performance_budget_interrupted"

    await asyncio.gather(*(worker(i) for i in range(concurrency)))
    try:
        _, final_ledger = await monitor.snapshot()
        if (
            final_ledger.get("unknown")
            or final_ledger.get("pending")
            or final_ledger.get("over_reserved")
        ):
            stop_reason = stop_reason or "performance_unresolved_cost"
        actual_total = money(final_ledger.get("spent_usd", "0")) + money(
            final_ledger.get("reserved_usd", "0")
        )
        if actual_total - money(plan.get("initial_total_usd", "0")) > issued_cost:
            stop_reason = stop_reason or "performance_cost_bound_exceeded"
        if int(final_ledger.get("calls", 0)) > plan.get("initial_model_calls", 0) + issued_calls:
            stop_reason = stop_reason or "performance_model_call_bound_exceeded"
    except Exception as exc:
        final_ledger = getattr(monitor, "last_ledger", final_ledger) or final_ledger
        stop_reason = stop_reason or (
            str(exc)
            if str(exc).startswith(("performance_", "acceptance_"))
            else "performance_final_audit_unavailable"
        )
    elapsed = time.monotonic() - started
    report = summarize(
        rows,
        elapsed_seconds=elapsed,
        duration=duration,
        concurrency=concurrency,
        launched=launched,
        stop_reason=stop_reason,
    )
    report.update(
        cost_plan=plan,
        ledger=final_ledger,
        frozen_identity=monitor.frozen,
        samples=rows,
        issued_worst_cost_usd=str(issued_cost),
        issued_model_call_bound=issued_calls,
    )
    return report


def summarize(
    rows: list[dict],
    *,
    elapsed_seconds: float,
    duration: float,
    concurrency: int,
    launched: int,
    stop_reason: str | None,
) -> dict:
    groups = {}
    gates: dict[str, bool] = {}
    for kind in ("rag", "agent"):
        for outcome in ("answer", "refusal"):
            bucket = [r for r in rows if r["kind"] == kind and r["expected_outcome"] == outcome]
            complete = [
                r
                for r in bucket
                if r["ok"] and r.get("protocol_complete") and r.get("actual_outcome") == outcome
            ]
            completion = distribution(
                [
                    r["final_completion_ms"]
                    for r in complete
                    if r.get("final_completion_ms") is not None
                ]
            )
            ttft = distribution(
                [r["first_delta_ms"] for r in complete if r.get("first_delta_ms") is not None]
            )
            groups[f"{kind}_{outcome}"] = {
                "attempted": len(bucket),
                "complete": len(complete),
                "failed": len(bucket) - len(complete),
                "completion_ms": completion,
                "ttft_ms": ttft,
                "first_event_ms": distribution(
                    [r["first_event_ms"] for r in complete if r.get("first_event_ms") is not None]
                ),
                "semantic_refusal": "checked_from_done"
                if kind == "rag"
                else "checked_from_persisted_result",
            }
            gates[f"{kind}_{outcome}_completion"] = bool(
                completion["count"] and completion["p95"] <= 20000 and completion["p99"] <= 45000
            )
            if outcome == "answer":
                gates[f"{kind}_answer_samples"] = len(complete) >= 300
            if kind == "rag" and outcome == "answer":
                gates["rag_ttft"] = bool(
                    ttft
                    and ttft["count"]
                    and ttft["count"] == len(complete)
                    and ttft["p95"] <= 5000
                )
    success = sum(
        r["ok"]
        and r.get("protocol_complete", False)
        and r.get("actual_outcome") == r["expected_outcome"]
        for r in rows
    )
    http_errors = sum(
        r.get("http_status", 0) != 200 or r.get("reason") in {"timeout", "transport_error"}
        for r in rows
    )
    # 分母保留所有发起，包括没有收到响应或done的样本。
    gates.update(
        full_profile=duration == 1800 and concurrency == 10 and elapsed_seconds >= 1800,
        no_interruption=stop_reason is None,
        no_missing_requests=launched == len(rows),
        refusal_samples=sum(g["complete"] for k, g in groups.items() if k.endswith("refusal"))
        >= 100,
        http_error_rate=bool(launched and http_errors / launched < 0.005),
        logical_success_rate=bool(launched and success / launched > 0.995),
        approval_safe=not any(r.get("approval_safety_violation") for r in rows),
        semantic_outcomes_observed=bool(rows)
        and all(r.get("actual_outcome") in {"answer", "refusal"} for r in rows),
    )
    return {
        "schema_version": 1,
        "status": "passed"
        if all(gates.values())
        else "incomplete"
        if stop_reason or not gates["full_profile"]
        else "failed",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "requested_duration_seconds": duration,
        "elapsed_seconds_including_drain": elapsed_seconds,
        "concurrency": concurrency,
        "launched": launched,
        "completed_records": len(rows),
        "succeeded": success,
        "http_error_rate": http_errors / launched if launched else None,
        "logical_success_rate": success / launched if launched else None,
        "stop_reason": stop_reason,
        "groups": groups,
        "gates": gates,
        "scope": "Only this 30-minute acceptance window; no claim about a 30-day SLO.",
        "agent_contract": "Read-only search_knowledge plan completion; first event is not a token. Agent SSE has no answer/refusal result.",
    }


def merge_reports(k6: dict, sse: dict, k6_exit: int, sse_exit: int) -> dict:
    configured = k6.get("configured_load", {})
    load = k6.get("load_validity", {})
    flows = k6.get("flows", {})
    gates = {
        "k6_exit": k6_exit == 0,
        "sse_exit": sse_exit == 0,
        "sse_passed": sse.get("status") == "passed",
        "readonly_k6_mode": set(configured) == {"login_users", "readonly_api"},
        "login_50_vus": configured.get("login_users", {}).get("vus") == 50,
        "readonly_50_rps": configured.get("readonly_api", {}).get("rate") == 50,
        "full_k6_window": load.get("sustained_load_completed") is True,
        "no_dropped_iterations": load.get("dropped_iterations") == 0,
        "no_duplicate_streams": not (
            flows.get("rag", {}).get("http_attempted", 0)
            or flows.get("agent", {}).get("http_attempted", 0)
        ),
    }
    for name in ("login", "readonly_api"):
        flow = flows.get(name, {})
        gates[f"{name}_logical_success"] = bool(
            flow.get("logical_operations")
            and flow.get("success_rate_per_logical_operation", 0) > 0.995
            and not flow.get("unfinished_http_requests")
        )
    return {
        "schema_version": 1,
        "status": "passed" if all(gates.values()) else "incomplete",
        "gates": gates,
        "k6_exit": k6_exit,
        "sse_exit": sse_exit,
        "sse_status": sse.get("status"),
        "cost_ledger": sse.get("ledger"),
        "frozen_identity": sse.get("frozen_identity"),
    }


def write_output(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n")
    temp.replace(path)


async def main_run(args) -> dict:
    import httpx

    cases, suite_hash = fixed_cases()
    contract = json.loads(args.cost_bounds.read_text())
    validate_bound_sources(contract)
    monitor = DatabaseMonitor(args.workspace_id, args.user_id, args.kb_id)
    runtime, ledger = await monitor.snapshot()
    plan = quota_plan(contract, runtime, ledger)
    if plan["max_stream_requests"] < (14 if args.pilot else 840):
        return {
            "status": "blocked",
            "provider_calls": 0,
            "reason": "performance_budget_or_quota_insufficient",
            "cost_plan": plan,
            "ledger": ledger,
        }
    if not args.execute:
        return {
            "status": "ready",
            "provider_calls": 0,
            "cost_plan": plan,
            "ledger": ledger,
            "frozen_identity": monitor.frozen,
            "suite_sha256": suite_hash,
        }
    if not args.base_url or not os.environ.get("K6_EMAIL") or not os.environ.get("K6_PASSWORD"):
        raise ValueError("performance_login_configuration_missing")
    if not args.pilot:
        if not args.pilot_report:
            raise ValueError("performance_prior_slow_path_pilot_required")
        pilot = json.loads(args.pilot_report.read_text())
        if (
            pilot.get("status") != "pilot_passed"
            or pilot.get("frozen_identity") != monitor.frozen
            or pilot.get("suite_sha256") != suite_hash
            or pilot.get("cost_plan", {}).get("source_contract_sha256")
            != plan["source_contract_sha256"]
        ):
            raise ValueError("performance_pilot_missing_failed_or_changed")
    # 一个真实非Demo身份同时供k6和SSE消费；HTTP认证失败不发送模型请求。
    async with httpx.AsyncClient(timeout=50, follow_redirects=False, trust_env=False) as client:
        login = await client.post(
            args.base_url.rstrip("/") + "/api/v1/auth/login",
            data={"username": os.environ["K6_EMAIL"], "password": os.environ["K6_PASSWORD"]},
        )
        token = login.json().get("access_token") if login.status_code == 200 else None
        if not isinstance(token, str) or not token:
            raise ValueError("performance_login_failed")
        client.cookies.clear()
        me = await client.get(
            args.base_url.rstrip("/") + "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        if me.status_code != 200 or str(me.json().get("id")) != str(args.user_id):
            raise ValueError("performance_login_identity_mismatch")
        if args.pilot:
            plan["max_stream_requests"] = 14
        report = await run_load(
            client,
            base_url=args.base_url.rstrip("/"),
            kb_id=str(args.kb_id),
            token=token,
            cases=cases,
            plan=plan,
            monitor=monitor,
            duration=60 if args.pilot else 1800,
            concurrency=2 if args.pilot else 10,
            per_kind_limit=7 if args.pilot else None,
            checkpoint=lambda value: write_output(args.output, value),
        )
        report["suite_sha256"] = suite_hash
        if args.pilot:
            sample = report["samples"]
            gates = {
                "fixed_seven_each_kind": all(
                    {r["case_id"] for r in sample if r["kind"] == kind}
                    == {c["case_id"] for c in cases}
                    for kind in ("rag", "agent")
                ),
                "exact_14_completed": len(sample) == 14
                and all(r["ok"] and r.get("protocol_complete") for r in sample),
                "actual_outcomes": all(
                    r.get("actual_outcome") == r["expected_outcome"] for r in sample
                ),
                "regeneration_path_observed": any(
                    e["type"] == "correction_start"
                    for r in sample
                    if r["kind"] == "rag"
                    for e in r["events"]
                ),
                "slow_path_latency": all(
                    r.get("final_completion_ms") is not None and r["final_completion_ms"] <= 20000
                    for r in sample
                ),
                "cost_resolved": not report["ledger"].get("pending")
                and not report["ledger"].get("unknown"),
            }
            report.update(
                pilot_gates=gates, status="pilot_passed" if all(gates.values()) else "pilot_failed"
            )
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--k6-manifest", action="store_true")
    parser.add_argument("--workspace-id", type=uuid.UUID)
    parser.add_argument("--user-id", type=uuid.UUID)
    parser.add_argument("--kb-id", type=uuid.UUID)
    parser.add_argument("--base-url")
    parser.add_argument("--cost-bounds", type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--pilot-report", type=Path)
    parser.add_argument("--merge-k6", type=Path)
    parser.add_argument("--merge-sse", type=Path)
    parser.add_argument("--k6-exit", type=int, default=0)
    parser.add_argument("--sse-exit", type=int, default=0)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output already exists; preserve previous run and partial costs")
    try:
        if args.k6_manifest:
            try:
                from scripts.measure_streams import k6_manifest
            except ModuleNotFoundError:
                from measure_streams import k6_manifest
            env = dict(os.environ, K6_REAL_PROVIDER="0")
            report = k6_manifest(env)
            report["status"] = "ready"
            report["load"].update(
                stream_vus=0,
                max_rag_stream_requests=0,
                max_agent_stream_requests=0,
                max_total_stream_requests=0,
                stream_driver="external_real_sse",
                cap_semantics="No model streams issued by k6.",
            )
            report["cost_note"] = (
                "k6 only logs in and reads APIs. All model cost is governed by the performance workspace and external SSE driver."
            )
        elif args.merge_k6:
            report = merge_reports(
                json.loads(args.merge_k6.read_text()),
                json.loads(args.merge_sse.read_text()),
                args.k6_exit,
                args.sse_exit,
            )
        else:
            if not all((args.workspace_id, args.user_id, args.kb_id, args.cost_bounds)):
                raise ValueError("performance_scoped_configuration_missing")
            report = asyncio.run(main_run(args))
    except Exception as exc:
        previous = None
        if args.output.is_file():
            try:
                previous = json.loads(args.output.read_text())
            except (OSError, ValueError):
                pass
        report = {
            "status": "blocked",
            "provider_calls": 0 if not args.execute else None,
            "reason": str(exc)
            if str(exc).startswith(("performance_", "acceptance_"))
            else "performance_configuration_unavailable",
            "error_type": type(exc).__name__,
            "partial_report": previous,
        }
    write_output(args.output, report)
    return 0 if report["status"] in {"ready", "passed", "pilot_passed"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
