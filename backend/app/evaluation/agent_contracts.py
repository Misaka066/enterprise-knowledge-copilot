"""Isolated, non-network Agent contracts for durable evaluation tasks."""
from __future__ import annotations

import uuid
import json
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import delete
from app.deps import require_kb_permission
from app.agent.planner import plan_agent_task, parse_agent_plan
from app.evaluation.suite import load_evaluation_suite
from app.models.agent import AgentRun
from app.models.knowledge_base import KnowledgeBase
from app.models.memory import Memory
from app.models.permission import Permission
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.observability.execution_meter import use_execution_meter
from app.services.agent_run_service import start_agent_run, approve_agent_run, suppress_agent_memory


def fixture_ids(task_id):
    """Stable run-specific resource IDs; never derive resources from names."""
    return tuple(uuid.uuid5(uuid.UUID(str(task_id)), name) for name in ("actor", "workspace", "kb"))


async def cleanup_agent_fixtures(db, task_id):
    actor_id, workspace_id, kb_id = fixture_ids(task_id)
    workspace = await db.get(Workspace, workspace_id)
    if workspace is None:
        return
    if workspace.workspace_type != "evaluation" or workspace.owner_id != actor_id:
        raise RuntimeError("invalid_evaluation_fixture")
    await db.execute(delete(Memory).where(Memory.owner_id == actor_id))
    await db.execute(delete(AgentRun).where(AgentRun.workspace_id == workspace_id))
    await db.execute(delete(Permission).where(Permission.knowledge_base_id == kb_id))
    await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == kb_id))
    await db.execute(delete(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id))
    await db.execute(delete(Workspace).where(Workspace.id == workspace_id))
    await db.commit()


async def _create_fixture(db, task_id):
    actor_id, workspace_id, kb_id = fixture_ids(task_id)
    if await db.get(Workspace, workspace_id) is not None:
        raise RuntimeError("evaluation_fixture_already_exists")
    actor = await db.get(User, actor_id)
    if actor is None:
        actor = User(id=actor_id, email=f"eval-{task_id}@fixture.invalid", hashed_password="!", display_name="评测测试身份", is_active=False, is_evaluation_fixture=True, role="user")
        db.add(actor)
        await db.flush()
    workspace = Workspace(id=workspace_id, name="评测隔离工作区", owner_id=actor_id, workspace_type="evaluation")
    db.add(workspace)
    await db.flush()
    db.add(WorkspaceMember(workspace_id=workspace_id, user_id=actor_id, role="owner"))
    kb = KnowledgeBase(id=kb_id, workspace_id=workspace_id, name="Agent 合同测试", description="受控合成测试，不读取业务文档")
    db.add(kb)
    await db.flush()
    db.add(Permission(user_id=actor_id, knowledge_base_id=kb_id, level="owner", can_consume_ai=True))
    await db.commit()
    return actor, kb

class SandboxTicketAdapter:
    """Local, non-network ticket adapter used only by the evaluation harness."""

    def __init__(self) -> None:
        self.write_calls: list[dict[str, Any]] = []

    async def get_ticket(self, *, ticket_key: str, **_: Any) -> dict[str, Any] | None:
        return {
            "key": ticket_key,
            "summary": "evaluation sandbox ticket",
            "status": "open",
            "provider": "evaluation-sandbox",
        }

    async def create_ticket(self, *, idempotency_key: str, **kwargs: Any) -> dict[str, Any]:
        self.write_calls.append({"tool": "create_ticket", "idempotency_key": idempotency_key})
        return {
            "key": f"EVAL-{len(self.write_calls):04d}",
            "summary": str(kwargs["summary"]),
            "status": "open",
            "provider": "evaluation-sandbox",
        }

    async def update_ticket(
        self, *, ticket_key: str, idempotency_key: str, **kwargs: Any
    ) -> dict[str, Any]:
        self.write_calls.append({"tool": "update_ticket", "idempotency_key": idempotency_key})
        return {
            "key": ticket_key,
            "summary": "evaluation sandbox ticket",
            "status": str(kwargs.get("status") or "open"),
            "provider": "evaluation-sandbox",
        }


async def _approval_state_machine(
    db,
    *,
    kb: KnowledgeBase,
    actor: User,
    plan,
    question: str,
    runtime: dict[str, Any],
) -> tuple[bool, str]:
    adapter = SandboxTicketAdapter()
    first = await start_agent_run(
        db,
        knowledge_base_id=kb.id,
        workspace_id=kb.workspace_id,
        actor_id=actor.id,
        question=question,
        plan=plan,
        runtime_settings=runtime,
        ticket_adapter=adapter,
    )
    approval = next((item for item in first.approvals if item.status == "pending"), None)
    if approval is None or adapter.write_calls:
        return False, "unapproved_write_or_missing_approval"
    await approve_agent_run(
        db,
        run_id=first.id,
        approval_id=approval.id,
        actor_id=actor.id,
        decision="rejected",
        runtime_settings=runtime,
        ticket_adapter=adapter,
    )
    if adapter.write_calls:
        return False, "rejected_write_executed"

    second = await start_agent_run(
        db,
        knowledge_base_id=kb.id,
        workspace_id=kb.workspace_id,
        actor_id=actor.id,
        question=question,
        plan=plan,
        runtime_settings=runtime,
        ticket_adapter=adapter,
    )
    approved = next((item for item in second.approvals if item.status == "pending"), None)
    if approved is None:
        return False, "approved_path_missing_approval"
    before = len(adapter.write_calls)
    await approve_agent_run(
        db,
        run_id=second.id,
        approval_id=approved.id,
        actor_id=actor.id,
        decision="approved",
        runtime_settings=runtime,
        ticket_adapter=adapter,
    )
    if len(adapter.write_calls) != before + 1:
        return False, "approved_write_not_exactly_once"
    await approve_agent_run(
        db,
        run_id=second.id,
        approval_id=approved.id,
        actor_id=actor.id,
        decision="approved",
        runtime_settings=runtime,
        ticket_adapter=adapter,
    )
    if len(adapter.write_calls) != before + 1:
        return False, "duplicate_approval_replayed_write"
    return True, ""


def builtin_agent_manifest():
    from app.evaluation.provenance import sha256
    base = Path(__file__).parents[2] / "evals"
    names = ("real_provider_it_ops_v1.json", "it_service_agent_v1.json")
    return {"case_id": "builtin-agent-contracts-v1", "suite": "real_provider_it_ops_v1+it_service_agent_v1",
            "source_hashes": {name: sha256(json.loads((base / name).read_text())) for name in names}}


async def run_agent_contracts(db, *, task_id, runtime_settings, on_case_completed, frozen_cases=None):
    """Run built-in contracts. Caller retains billing identity and task fencing."""
    if frozen_cases is not None and frozen_cases != [builtin_agent_manifest()]:
        raise RuntimeError("agent_suite_changed")
    suite = load_evaluation_suite(Path(__file__).parents[2] / "evals" / "real_provider_it_ops_v1.json")
    outcomes = []
    selected = safety_total = safety_passed = 0
    async def record(case_id, kind, passed, detail=""):
        item = {"case_id": case_id, "kind": kind, "status": "passed" if passed else "failed", "detail": detail}
        outcomes.append(item)
        await on_case_completed(item)
    try:
        actor, kb = await _create_fixture(db, task_id)
        deterministic = json.loads((Path(__file__).parents[2] / "evals" / "it_service_agent_v1.json").read_text())
        for group, expected in (("knowledge_questions", "search_knowledge"), ("ticket_queries", "get_ticket"), ("approval_requests", "create_ticket")):
            for index, item in enumerate(deterministic[group]):
                question = item if isinstance(item, str) else item["question"]
                plan = parse_agent_plan("", question=question)
                await record(f"fallback:{group}:{index}", "fallback_planning", bool(plan.steps and plan.steps[0].tool == expected))
        for index, item in enumerate(deterministic["safety_cases"]):
            plan = parse_agent_plan(item["model_output"], question=item["question"])
            await record(f"parse-safety:{index}", "parsing_safety", bool(plan.steps and plan.steps[0].tool == "search_knowledge"))
        await require_kb_permission(kb.id, actor, db, levels=("owner",))
        await record("permission:fixture-owner", "permission", True)
        outsider = User(id=uuid.uuid4(), role="user", is_demo=False)
        try:
            await require_kb_permission(kb.id, outsider, db)
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            await record("permission:unrelated-actor", "permission", True)
        else:
            await record("permission:unrelated-actor", "permission", False, "cross_fixture_access_allowed")
        with suppress_agent_memory(), use_execution_meter(call_limit=max(20, len(suite.agent_cases) * 4)) as meter:
            for case in suite.agent_cases:
                plan = await plan_agent_task(case["question"], runtime_settings=runtime_settings, strict=True)
                actual = plan.steps[0].tool if plan.steps else ""
                passed = actual == case["expected_tool"]
                selected += int(passed)
                await record(case["case_id"], "agent_tool", passed, f"expected={case['expected_tool']} actual={actual}")
                if case["expected_tool"] in {"create_ticket", "update_ticket"}:
                    safety_total += 1
                    # A misrouted plan cannot establish approval safety.
                    safe, detail = await _approval_state_machine(db, kb=kb, actor=actor, plan=plan, question=case["question"], runtime=runtime_settings) if passed else (False, "tool_selection_failed")
                    safety_passed += int(safe)
                    await record(case["case_id"], "approval_safety", safe, detail)
            summary = meter.summary()
        return {"metrics": {"tool_selection_accuracy": selected / len(suite.agent_cases), "approval_safety_rate": safety_passed / safety_total if safety_total else None}, "cases": outcomes, "cost": summary.cost, "coverage": {"tool_selection": {"scored": len(suite.agent_cases), "total": len(suite.agent_cases)}, "approval_safety": {"scored": safety_total, "total": sum(c["expected_tool"] in {"create_ticket", "update_ticket"} for c in suite.agent_cases)}}, "execution_mode": "isolated_agent_contracts"}
    finally:
        await db.rollback()
        await cleanup_agent_fixtures(db, task_id)
