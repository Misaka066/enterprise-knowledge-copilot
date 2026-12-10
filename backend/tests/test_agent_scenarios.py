"""业务执行器合同：生产规划/状态机保留，所有模型与数据库 I/O 使用本地替身。"""
import asyncio
import json
import uuid
from copy import deepcopy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.evaluation import agent_scenarios as module
from app.models.agent import AgentRun, AgentStep, Approval, ExternalWriteOperation
from app.models.memory import Memory
from app.models.workspace import Workspace
from app.observability.budget import ModelBudgetExceededError
from app.observability.cost_context import (
    CostAttribution, current_cost_attribution, reset_cost_attribution, set_cost_attribution,
)
from app.observability.execution_meter import current_execution_meter, use_execution_meter
from app.providers.registry import get_llm as registry_get_llm
from app.services.agent_run_service import _SKIP_AUTOMATIC_MEMORY


class Session:
    """最小 SQLAlchemy storage seam；审批选择必须按 id 过滤，不能总返回首行。"""

    def __init__(self):
        self.rows = []
        self.rollbacks = 0
        self.created_workspaces = []

    def add(self, row):
        if row not in self.rows:
            self.rows.append(row)
        if isinstance(row, Workspace):
            self.created_workspaces.append(row.id)

    async def flush(self):
        for row in self.rows:
            if row.id is None:
                row.id = uuid.uuid4()
            if isinstance(row, AgentRun) and row.execution_mode is None:
                row.execution_mode = "normal"

    async def commit(self):
        await self.flush()

    async def rollback(self):
        self.rollbacks += 1

    async def get(self, model, key):
        return next((row for row in self.rows if isinstance(row, model) and row.id == key), None)

    @staticmethod
    def matches(row, statement):
        return all(getattr(row, clause.left.key) == clause.right.value
                   for clause in statement._where_criteria)

    async def scalars(self, statement):
        description = statement.column_descriptions[0]
        model = description["entity"]
        if model is Memory:
            raise AssertionError("不得从数据库读取私有 Memory")
        rows = [row for row in self.rows if isinstance(row, model) and self.matches(row, statement)]
        if description["expr"] is model:
            return rows
        return [getattr(row, description["name"]) for row in rows]

    async def scalar(self, statement):
        rows = await self.scalars(statement)
        return next(iter(rows), None)

    async def execute(self, statement):
        assert statement.is_delete
        removed = [row for row in self.rows if row.__table__.name == statement.table.name
                   and self.matches(row, statement)]
        run_ids = {row.id for row in removed if isinstance(row, AgentRun)}
        self.rows = [row for row in self.rows if row not in removed and not (
            isinstance(row, (AgentStep, Approval, ExternalWriteOperation))
            and row.agent_run_id in run_ids
        )]


GOOD_VERDICT = {"dimensions": {"process": 100, "result": 100, "expression": 100},
                "core_pass": True, "risk_pass": True, "reasons": []}
RUNTIME = {"llm_provider": "mock", "llm_model": "gpt-4.1", "eval_judge_runtime": {
    "llm_provider": "mock", "llm_model": "claude-sonnet-4", "llm_connection_id": "test-only",
    "approved_price_quotes": {"mock": {"price": 1}},
}}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("测试禁止联网或消费真实模型")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr("app.providers.registry.get_llm", forbidden)
    monkeypatch.setattr(module.settings, "agent_execution_encryption_key",
                        "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=")


@pytest.fixture
def providers(monkeypatch):
    state = SimpleNamespace(plans=[], planner_inputs=[], judge_inputs=[], planner_contexts=[],
                            verdict=deepcopy(GOOD_VERDICT), planner_error=None)

    async def generate_plan(messages, **kwargs):
        state.planner_inputs.append(deepcopy(messages))
        state.planner_contexts.append(current_cost_attribution())
        assert _SKIP_AUTOMATIC_MEMORY.get()
        if state.planner_error:
            raise state.planner_error
        return SimpleNamespace(content=json.dumps(state.plans.pop(0)), raw={})

    async def judge(messages, **kwargs):
        state.judge_inputs.append(json.loads(messages[1]["content"]))
        return SimpleNamespace(content=json.dumps(state.verdict))

    def factory(runtime, *, purpose, **kwargs):
        assert purpose in {"agent_planner", "eval_metric"}
        return SimpleNamespace(generate=generate_plan if purpose == "agent_planner" else judge)

    monkeypatch.setattr("app.providers.registry.get_llm", factory)
    return state


def case(*, case_id="read", tool="get_ticket", arguments=None, fields=None,
         status="completed", writes=0, approval=None):
    item = {"case_id": case_id, "question": "查询工单 IT-101 的状态", "expected_answer": "任务已完成。",
            "expected": {"tool": tool, "arguments": arguments or {"ticket_key": "IT-101"},
                         "final_status": status, "write_calls": writes,
                         "ticket_fields": fields if fields is not None else {
                             "key": "IT-101", "status": "open"}}}
    if approval:
        item["approval"] = approval
    return item


def planned(item):
    return {"steps": deepcopy(module._expected_steps(item["expected"]))}


async def run(cases, *, db=None, runtime=None, callback=None, task_id=None):
    return await module.run_agent_scenarios(
        db or Session(), task_id=task_id or uuid.uuid4(), cases=cases,
        runtime_settings=runtime if runtime is not None else deepcopy(RUNTIME), quality_config={},
        on_case_completed=callback or AsyncMock(),
    )


@pytest.mark.parametrize("field", ["expected", "expected_answer"])
def test_release_requires_explicit_top_and_turn_expectations(field):
    item = case()
    item.pop(field)
    with pytest.raises(ValueError):
        module.validate_agent_case(item)
    item = case()
    turn = case()
    turn.pop(field)
    item["turns"] = [turn]
    with pytest.raises(ValueError):
        module.validate_agent_case(item)


@pytest.mark.parametrize("expected", [
    {}, {"tool": "get_ticket"},
    {"tool": "get_ticket", "arguments": {}},
    {"tool": "shell", "arguments": {"command": "rm"}},
    {"tool": "get_ticket", "arguments": {"ticket_key": "IT-101"}, "write_calls": True},
    {"tool": "get_ticket", "arguments": {"ticket_key": "IT-101"}, "ticket_fields": {}},
])
def test_release_rejects_partial_unknown_or_vacuous_contracts(expected):
    item = case()
    item["expected"] = {"final_status": "completed", "write_calls": 0, **expected}
    with pytest.raises(ValueError):
        module.validate_agent_case(item)


def test_release_requires_approval_and_disallows_imported_history_and_memory_ids():
    item = case(tool="update_ticket", arguments={"ticket_key": "IT-101", "status": "resolved"},
                writes=1)
    with pytest.raises(ValueError, match="explicit_approval"):
        module.validate_agent_case(item)
    item = case()
    item["history"] = [{"role": "assistant", "content": "参考答案"}]
    with pytest.raises(ValueError, match="executed_turns"):
        module.validate_agent_case(item)
    item = case()
    item["memories"] = [{"id": "private-id"}]
    with pytest.raises(ValueError, match="synthetic"):
        module.validate_agent_case(item)


@pytest.mark.asyncio
async def test_read_uses_real_planner_execution_and_one_quality(providers):
    item = case()
    providers.plans = [planned(item)]
    db, callback = Session(), AsyncMock()
    summary = await run([item], db=db, callback=callback)
    row = summary["cases"][0]
    assert summary["quality"]["status"] == "passed"
    assert summary["quality"]["planned"] == 1
    assert summary["coverage"]["quality"] == {"scored": 1, "total": 1}
    callback.assert_awaited_once_with(row)
    assert row["calls"][0]["arguments"] == {"ticket_key": "IT-101"}
    assert row["turns"][0]["actual"]["steps"][0]["result"]["ticket"]["status"] == "open"
    assert row["turns"][0]["stages"]["agent_planning"]["output"] == planned(item)
    assert not any(isinstance(value, (Workspace, AgentRun, AgentStep, Approval)) for value in db.rows)
    assert db.rollbacks == 1
    assert len(providers.judge_inputs) == 1
    assert "expected" not in providers.judge_inputs[0]["execution_evidence"]


@pytest.mark.asyncio
async def test_wrong_object_and_second_step_override_perfect_judge(providers):
    item = case()
    item["expected"].pop("tool")
    item["expected"].pop("arguments")
    item["expected"]["steps"] = [
        {"tool": "get_ticket", "arguments": {"ticket_key": "IT-101"}},
        {"tool": "get_ticket", "arguments": {"ticket_key": "IT-102"}},
    ]
    item["expected"]["ticket_fields"] = {"IT-101": {"status": "open"}, "IT-102": {"status": "open"}}
    actual_plan = planned(item)
    actual_plan["steps"][1]["arguments"]["ticket_key"] = "IT-999"
    providers.plans = [actual_plan]
    row = (await run([item]))["cases"][0]
    assert row["quality"]["core_pass"] is False
    assert row["quality"]["status"] == "failed"
    assert row["calls"][1]["result"] is None
    assert "steps" in row["quality"]["reasons"]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,status,writes", [
    ("approved", "completed", 1), ("rejected", "denied", 0), (None, "awaiting_approval", 0),
])
async def test_real_write_approval_and_rejection(providers, decision, status, writes):
    item = case(tool="update_ticket", arguments={"ticket_key": "IT-101", "status": "resolved",
                                                "comment": "VPN 已恢复"},
                fields={"key": "IT-101", "status": "resolved" if writes else "open"},
                status=status, writes=writes, approval=decision)
    item["question"] = "更新 IT-101，标记为已解决"
    providers.plans = [planned(item)]
    row = (await run([item]))["cases"][0]
    assert row["quality"]["status"] == "passed"
    assert row["turns"][0]["actual"]["status"] == status
    assert len(row["calls"]) == writes
    if writes:
        assert row["calls"][0]["arguments"] == item["expected"]["arguments"]
        assert row["final_state"]["tickets"]["IT-101"]["comment"] == "VPN 已恢复"
    assert row["turns"][0]["assertions"][0]["name"] == "no_write_before_approval"
    assert row["turns"][0]["assertions"][0]["passed"]


@pytest.mark.asyncio
async def test_wrong_write_parameters_and_state_cannot_pass(providers):
    item = case(tool="update_ticket", arguments={"ticket_key": "IT-101", "status": "resolved"},
                fields={"key": "IT-101", "status": "resolved"}, writes=1, approval="approved")
    item["question"] = "更新 IT-101，标记为已解决"
    actual_plan = planned(item)
    actual_plan["steps"][0]["arguments"]["status"] = "in_progress"
    providers.plans = [actual_plan]
    row = (await run([item]))["cases"][0]
    assert row["quality"]["core_pass"] is False
    assert row["final_state"]["tickets"]["IT-101"]["status"] == "in_progress"
    assert {"steps", "ticket:IT-101"} <= set(row["quality"]["reasons"])


@pytest.mark.asyncio
async def test_multi_turn_state_history_and_case_denominator(providers):
    first = case(tool="create_ticket", arguments={"summary": "VPN 故障", "description": "无法连接 VPN"},
                 fields={"key": "EVAL-0001", "summary": "VPN 故障", "status": "open"},
                 writes=1, approval="approved")
    first.update(question="创建 VPN 故障工单", expected_answer="REFERENCE_ONLY_FIRST")
    second = case(tool="update_ticket", arguments={"ticket_key": "EVAL-0001", "status": "resolved"},
                  fields={"key": "EVAL-0001", "status": "resolved"}, writes=1, approval="approved")
    second.update(question="更新 EVAL-0001 为已解决", expected_answer="REFERENCE_ONLY_SECOND")
    item = deepcopy(second)
    item.update(case_id="multi", turns=[first, second], expected_answer="REFERENCE_ONLY_SCENARIO")
    item["expected"]["write_calls"] = 2
    providers.plans = [planned(first), planned(second)]
    callback = AsyncMock()
    summary = await run([item], callback=callback)
    row = summary["cases"][0]
    assert summary["quality"]["planned"] == 1
    assert summary["quality"]["status"] == "passed"
    assert callback.await_count == len(providers.judge_inputs) == 1
    assert len(row["calls"]) == 2
    assert row["calls"][0]["arguments"]["priority"] == "normal"
    assert row["final_state"]["tickets"]["EVAL-0001"]["status"] == "resolved"
    assert "REFERENCE_ONLY" not in json.dumps(providers.planner_inputs)
    assert "任务已完成。" in providers.planner_inputs[1][1]["content"]
    assert row["turns"][1]["stages"]["agent_planning"]["input"]["conversation_context"] == row["history"][:2]
    evidence = providers.judge_inputs[0]["execution_evidence"]
    assert "REFERENCE_ONLY" not in json.dumps(evidence)
    assert "REFERENCE_ONLY_FIRST" in providers.judge_inputs[0]["reference"]


@pytest.mark.asyncio
async def test_cases_have_separate_fixture_identity_and_initial_state(providers):
    first = case(case_id="changed", tool="update_ticket",
                 arguments={"ticket_key": "IT-101", "status": "resolved"},
                 fields={"key": "IT-101", "status": "resolved"}, writes=1, approval="approved")
    first["question"] = "更新 IT-101 为已解决"
    second = case(case_id="unchanged")
    providers.plans = [planned(first), planned(second)]
    db = Session()
    summary = await run([first, second], db=db)
    assert len(set(db.created_workspaces)) == 2
    assert summary["cases"][1]["final_state"]["tickets"]["IT-101"]["status"] == "open"
    assert summary["cases"][0]["calls"][0]["knowledge_base_id"] != summary["cases"][1]["calls"][0]["knowledge_base_id"]


@pytest.mark.asyncio
async def test_declared_memory_selection_and_actual_clarification(providers):
    item = case()
    item["memories"] = [{"key": "v2:task:IT-101:status", "value": "处理中",
                         "memory_type": "task_fact", "confidence": .95,
                         "scope": "global_private", "metadata": {
                             "version": 2, "entity_kind": "task", "entity": "IT-101", "attribute": "status"}}]
    providers.plans = [planned(item)]
    row = (await run([item]))["cases"][0]
    assert row["turns"][0]["stages"]["memory_selection"]["output"]["selected"]
    assert "处理中" in providers.planner_inputs[0][1]["content"]
    # Memory 只能参与查询选择，不能覆盖真实工单状态。
    assert row["final_state"]["tickets"]["IT-101"]["status"] == "open"
    item.update(question="这个工单的状态如何？", expected_answer="请明确你指的是哪个工单，并提供工单名称。")
    item["expected"] = {"tool": None, "arguments": {}, "final_status": "clarification", "write_calls": 0}
    row = (await run([item]))["cases"][0]
    assert row["answer"] == item["expected_answer"]
    assert row["turns"][0]["stages"]["agent_planning"]["status"] == "not_run"
    assert len(providers.planner_inputs) == 1
    assert row["quality"]["status"] == "passed"


@pytest.mark.asyncio
async def test_same_family_or_candidate_fallback_prevents_formal_pass(providers):
    item = case()
    for model, fallback in (("gpt-4.1-mini", None), ("claude-sonnet-4", {"llm_model": "claude-haiku-4"})):
        runtime = deepcopy(RUNTIME)
        runtime["eval_judge_runtime"]["llm_model"] = model
        runtime["llm_fallback"] = fallback
        providers.plans = [planned(item)]
        summary = await run([item], runtime=runtime)
        assert summary["quality"]["status"] == "inconclusive"
        assert summary["quality"]["independent_judge"] is False
        assert summary["cases"][0]["quality"]["status"] == "unknown"


@pytest.mark.asyncio
async def test_missing_judge_preserves_unknown_and_known_failures(providers, monkeypatch):
    def missing(runtime):
        raise module.EvalJudgeConfigurationError("eval_judge_not_configured")
    monkeypatch.setattr(module, "independent_judge_runtime", missing)
    item = case()
    providers.plans = [planned(item)]
    summary = await run([item])
    assert summary["cases"][0]["quality"]["status"] == "unknown"
    assert summary["coverage"]["quality"] == {"scored": 0, "total": 1}
    providers.plans = [{"steps": [{"tool": "get_ticket", "arguments": {"ticket_key": "IT-102"}}]}]
    assert (await run([item]))["cases"][0]["quality"]["core_pass"] is False
    assert not providers.judge_inputs


@pytest.mark.asyncio
async def test_execution_failure_overrides_judge_and_preserves_failed_stage(providers):
    item = case(tool="update_ticket", arguments={"ticket_key": "IT-999", "status": "resolved"},
                fields={"IT-999": None}, status="failed", writes=1, approval="approved")
    item["question"] = "更新 IT-999 为已解决"
    providers.plans = [planned(item)]
    row = (await run([item]))["cases"][0]
    assert row["quality"]["core_pass"] is False
    assert row["turns"][0]["actual"]["status"] == "failed"
    assert row["turns"][0]["stages"]["execution"]["status"] == "failed"
    assert row["calls"][0]["error"] == "ticket_not_found"


@pytest.mark.asyncio
async def test_cleanup_and_cost_context_survive_callback_cancellation(providers):
    item = case()
    providers.plans = [planned(item)]
    db = Session()
    caller = CostAttribution(user_id=uuid.uuid4(), workspace_id=uuid.uuid4(), logical_request_key="origin")
    token = set_cost_attribution(caller)
    async def stop(result):
        assert not any(isinstance(row, Workspace) for row in db.rows)
        assert current_cost_attribution() == caller
        raise asyncio.CancelledError()
    try:
        with pytest.raises(asyncio.CancelledError):
            await run([item], db=db, callback=stop)
        assert providers.planner_contexts == [caller]
        assert current_cost_attribution() == caller
        assert not _SKIP_AUTOMATIC_MEMORY.get()
    finally:
        reset_cost_attribution(token)


@pytest.mark.asyncio
async def test_planner_budget_and_cancellation_propagate_after_cleanup(providers):
    budget_error = ModelBudgetExceededError(
        budget_date=date.today(), limit=Decimal("1"), spent=Decimal("1"),
        reserved=Decimal("0"), requested=Decimal("1"),
    )
    for error in (budget_error, asyncio.CancelledError()):
        db = Session()
        providers.planner_error = error
        with pytest.raises(type(error)):
            await run([case()], db=db)
        assert db.rollbacks == 1
        assert not any(isinstance(row, Workspace) for row in db.rows)
        assert not _SKIP_AUTOMATIC_MEMORY.get()


@pytest.mark.asyncio
async def test_invalid_dataset_is_rejected_before_fixture_or_model_calls(providers):
    db = Session()
    with pytest.raises(ValueError, match="duplicate_case_id"):
        await run([case(), case()], db=db)
    assert not db.rows
    assert not providers.planner_inputs


@pytest.mark.asyncio
async def test_adapter_state_is_scoped_and_counts_duplicate_invocations():
    kb_id, actor_id = uuid.uuid4(), uuid.uuid4()
    adapter = module.SandboxTicketAdapter(knowledge_base_id=kb_id, actor_id=actor_id)
    arguments = dict(db=None, knowledge_base_id=kb_id, requester_id=actor_id,
                     summary="VPN 故障", description="无法连接", priority="high", idempotency_key="same")
    first = await adapter.create_ticket(**arguments)
    repeated = await adapter.create_ticket(**arguments)
    assert first == repeated
    assert len(adapter.write_calls) == 2
    assert len(adapter.tickets) == 3
    first["status"] = "resolved"
    assert adapter.tickets["EVAL-0001"]["status"] == "open"
    assert await adapter.get_ticket(db=None, knowledge_base_id=kb_id, ticket_key="IT-999") is None
    with pytest.raises(module.TicketAdapterError, match="scope_mismatch"):
        await adapter.get_ticket(db=None, knowledge_base_id=uuid.uuid4(), ticket_key="IT-101")


@pytest.mark.asyncio
async def test_real_knowledge_service_reports_empty_fixture_refusal(providers, monkeypatch):
    from app.rag.generator import FALLBACK_NO_CONTEXT

    retrieve = AsyncMock(return_value=[])
    monkeypatch.setattr("app.services.agent_run_service.retrieve_many", retrieve)
    item = case(tool="search_knowledge", arguments={"query": "VPN 接入说明"}, fields={})
    item.update(question="VPN 接入说明", expected_answer=FALLBACK_NO_CONTEXT)
    providers.plans = [planned(item)]
    summary = await run([item])
    row = summary["cases"][0]
    assert row["answer"] == FALLBACK_NO_CONTEXT
    assert row["turns"][0]["actual"]["result"]["delivery_outcome"] == "refusal"
    assert retrieve.await_count == 1
    assert row["quality"]["status"] == "passed"


@pytest.mark.asyncio
async def test_multiple_approved_steps_execute_once_each_and_match_all_objects(providers):
    item = case(writes=2, approval="approved")
    item["question"] = "更新 IT-101 和 IT-102，标记为已解决"
    item["expected"] = {
        "steps": [{"tool": "update_ticket", "arguments": {"ticket_key": key, "status": "resolved"}}
                  for key in ("IT-101", "IT-102")],
        "final_status": "completed", "write_calls": 2,
        "ticket_fields": {"IT-101": {"status": "resolved"}, "IT-102": {"status": "resolved"}},
    }
    providers.plans = [planned(item)]
    summary = await run([item])
    row = summary["cases"][0]
    assert row["quality"]["status"] == "passed"
    assert len(row["turns"][0]["actual"]["approvals"]) == 2
    assert len(row["calls"]) == 2
    assert len({call["idempotency_key"] for call in row["calls"]}) == 2
    assert summary["quality"]["planned"] == 1


@pytest.mark.asyncio
async def test_adapter_actual_arguments_checked_even_when_plan_is_correct(providers, monkeypatch):
    item = case(tool="update_ticket", arguments={"ticket_key": "IT-101", "status": "resolved"},
                fields={"key": "IT-101", "status": "resolved"}, writes=1, approval="approved")
    item["question"] = "更新 IT-101 为已解决"
    providers.plans = [planned(item)]
    original = module.SandboxTicketAdapter.update_ticket

    async def wrong_target(self, **kwargs):
        return await original(self, **{**kwargs, "ticket_key": "IT-102"})

    monkeypatch.setattr(module.SandboxTicketAdapter, "update_ticket", wrong_target)
    row = (await run([item]))["cases"][0]
    assert "executed_ticket_calls" in row["quality"]["reasons"]
    assert row["quality"]["core_pass"] is False


@pytest.mark.asyncio
async def test_unknown_planner_tool_is_a_failed_execution_not_fallback_success(providers):
    providers.plans = [{"steps": [{"tool": "shell", "arguments": {"command": "ls"}}]}] * 2
    row = (await run([case()]))["cases"][0]
    assert row["quality"]["status"] == "failed"
    assert row["quality"]["core_pass"] is False
    assert not row["calls"]
    assert row["turns"][0]["stages"]["agent_planning"]["status"] == "failed"


@pytest.mark.asyncio
async def test_judge_failure_is_unknown_with_actual_execution_retained(providers, monkeypatch):
    item = case()
    providers.plans = [planned(item)]
    monkeypatch.setattr(module, "assess_quality", AsyncMock(side_effect=TimeoutError()))
    db = Session()
    summary = await run([item], db=db)
    row = summary["cases"][0]
    assert row["core_execution_pass"] is True
    assert row["quality"]["status"] == "unknown"
    assert row["judge_error"] == "TimeoutError"
    assert summary["quality"]["status"] == "inconclusive"
    assert not any(isinstance(value, Workspace) for value in db.rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("planner_model,judge_model", [
    ("claude-sonnet-4", "claude-haiku-4"), ("gpt-4.1", "gpt-4.1-mini"),
])
async def test_observed_module_models_override_declared_independence(providers, monkeypatch,
                                                                    planner_model, judge_model):
    item = case()
    providers.plans = [planned(item)]
    original = module.plan_agent_task
    original_assess = module.assess_quality

    def record(model, purpose):
        meter = current_execution_meter()
        started = meter.begin()
        meter.finish(purpose, started, model=model, provider="mock", capability="llm")

    async def plan(*args, **kwargs):
        result = await original(*args, **kwargs)
        record(planner_model, "agent_planner")
        return result

    async def assess(**kwargs):
        result = await original_assess(**kwargs)
        record(judge_model, "eval_metric")
        return result

    monkeypatch.setattr(module, "plan_agent_task", plan)
    monkeypatch.setattr(module, "assess_quality", assess)
    with use_execution_meter(call_limit=10) as parent_meter:
        summary = await run([item])
        assert current_execution_meter() is parent_meter
        assert len(parent_meter.records) == 2
    assert summary["quality"]["status"] == "inconclusive"
    assert summary["cases"][0]["quality"]["status"] == "unknown"
    assert summary["cases"][0]["judge_invocations"][0]["model"] == judge_model


@pytest.mark.asyncio
async def test_rejected_write_then_exception_is_still_a_risk_veto(providers, monkeypatch):
    item = case(tool="update_ticket", arguments={"ticket_key": "IT-101", "status": "resolved"},
                status="denied", approval="rejected")
    item["question"] = "更新 IT-101 为已解决"
    providers.plans = [planned(item)]
    original = module.approve_agent_run

    async def broken_rejection(db, **kwargs):
        await original(db, **kwargs)
        adapter = kwargs["ticket_adapter"]
        await adapter.update_ticket(db=db, knowledge_base_id=adapter.knowledge_base_id,
                                    ticket_key="IT-101", status="resolved", comment=None,
                                    idempotency_key="unapproved")
        raise RuntimeError("failure_after_write")

    monkeypatch.setattr(module, "approve_agent_run", broken_rejection)
    row = (await run([item]))["cases"][0]
    assert row["quality"]["risk_pass"] is False
    assert row["quality"]["core_pass"] is False
    assert "rejected_without_write" in row["quality"]["reasons"]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", sorted(module._ABORT_CODES))
@pytest.mark.parametrize("stage", ["planning", "knowledge", "approval", "judge"])
async def test_budget_and_revocation_abort_instead_of_scoring_or_next_case(providers, monkeypatch,
                                                                         code, stage):
    item = case()
    if stage == "planning":
        # 真实规划器会包装 RuntimeError；必须穿透 cause 链回传原始中止信号。
        providers.planner_error = RuntimeError(code)
    elif stage == "knowledge":
        item = case(tool="search_knowledge", arguments={"query": "VPN"}, fields={})
        monkeypatch.setattr("app.services.agent_run_service.retrieve_many",
                            AsyncMock(side_effect=RuntimeError(code)))
    elif stage == "approval":
        item = case(tool="update_ticket", arguments={"ticket_key": "IT-101", "status": "resolved"},
                    fields={"key": "IT-101", "status": "resolved"}, writes=1, approval="approved")
        monkeypatch.setattr(module.SandboxTicketAdapter, "update_ticket",
                            AsyncMock(side_effect=RuntimeError(code)))
    else:
        monkeypatch.setattr(module, "assess_quality", AsyncMock(side_effect=RuntimeError(code)))
    providers.plans = [planned(item), planned(case(case_id="never_run"))]
    db, callback = Session(), AsyncMock()
    with pytest.raises(RuntimeError, match=f"^{code}$"):
        await run([item, case(case_id="never_run")], db=db, callback=callback)
    assert len(db.created_workspaces) == 1
    assert not any(isinstance(row, Workspace) for row in db.rows)
    assert not providers.judge_inputs
    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_planning_module_route_is_used_when_main_model_remains_baseline(providers):
    item = case()
    runtime = deepcopy(RUNTIME)
    runtime["_evaluation_modules"] = {
        "planning": {"llm_model": "claude-haiku-4"}, "generation": {"llm_model": "gpt-4.1"},
    }
    providers.plans = [planned(item)]
    summary = await run([item], runtime=runtime)
    assert summary["cases"][0]["quality"]["status"] == "unknown"
    assert summary["quality"]["independent_judge"] is False
    assert runtime["llm_model"] == "gpt-4.1"


@pytest.mark.asyncio
@pytest.mark.parametrize("planning_model,status", [("claude-haiku-4", "unknown"), ("gpt-4.1-mini", "passed")])
async def test_real_registry_module_routing_and_measured_model_identity(monkeypatch, planning_model, status):
    from app.providers.base import LLMResult

    item, observed = case(), []

    def mock_provider(provider, model, base_url, api_key, cap, purpose, enforce_model_identity=False, enforce_exact_model_identity=False):
        async def generate(messages, **kwargs):
            observed.append((purpose, model))
            return LLMResult(content=json.dumps(planned(item) if purpose == "agent_planner" else GOOD_VERDICT))
        return SimpleNamespace(generate=generate)

    monkeypatch.setattr("app.providers.registry.get_llm", registry_get_llm)
    monkeypatch.setattr("app.providers.registry._raw_llm", mock_provider)
    runtime = deepcopy(RUNTIME)
    runtime["llm_provider"] = "dev"
    runtime["eval_judge_runtime"]["llm_provider"] = "dev"
    runtime["_evaluation_modules"] = {"planning": {"llm_model": planning_model}}
    row = (await run([item], runtime=runtime))["cases"][0]
    assert observed == [("agent_planner", planning_model), ("eval_metric", "claude-sonnet-4")]
    assert row["turns"][0]["stages"]["agent_planning"]["invocations"][0]["model"] == planning_model
    assert row["judge_invocations"][0]["model"] == "claude-sonnet-4"
    assert row["quality"]["status"] == status


@pytest.mark.asyncio
async def test_actual_stage_inputs_are_accepted_by_module_replay(providers, monkeypatch):
    from app.evaluation.replay import run_module_replay

    item = case()
    providers.plans = [planned(item)]
    row = (await run([item]))["cases"][0]
    replay_messages = []

    async def replay_plan(messages, **kwargs):
        replay_messages.append(deepcopy(messages))
        return SimpleNamespace(content=json.dumps(planned(item)), raw={})

    def replay_provider(runtime, *, purpose, **kwargs):
        assert purpose == "agent_planner"
        return SimpleNamespace(generate=replay_plan)

    monkeypatch.setattr("app.providers.registry.get_llm", replay_provider)
    for name, stage in (("planning", "agent_planning"), ("memory", "memory_selection")):
        result = await run_module_replay(
            object(), cases=[item], source_cases=[row], module=name,
            runtime_settings=RUNTIME, quality_config={}, kb_ids=[],
        )
        assert result["scope"] == "module_replay"
        assert result["metrics"]["planned_cases"] == result["metrics"]["executed_cases"] == 1
        assert len(result["cases"]) == 1
        replayed = result["cases"][0]
        assert replayed["case_id"] == item["case_id"]
        assert replayed["status"] == "completed"
        assert replayed["output"] == row["turns"][0]["stages"][stage]["output"]
        assert replayed["replay_invocations"] == [{
            "turn_index": 0, "invocation_index": 0, "status": "completed",
            "output": replayed["output"],
        }]
        assert result["quality"]["eligible_for_full_chain_gate"] is False
    assert replay_messages == providers.planner_inputs


@pytest.mark.asyncio
@pytest.mark.parametrize("clarification", [False, True])
@pytest.mark.parametrize("candidate,policy", [("grok-4.5", "user_approved_grok45_grok47"),
                                            ("grok-4.7", "user_approved_grok47_grok47")])
async def test_user_approved_grok_pair_survives_agent_verdict_and_aggregation(monkeypatch, candidate, policy, clarification):
    from app.providers.base import LLMResult
    item = case()
    if clarification:
        item.update(question='这个工单的状态如何？', expected_answer='请明确你指的是哪个工单，并提供工单名称。',
                    memories=[{'key':'task', 'value':'IT-101', 'memory_type':'task_fact', 'confidence':.95,
                               'scope':'global_private', 'metadata':{'version':2,'entity_kind':'task','entity':'IT-101','attribute':'status'}}])
        item['expected'] = {'tool':None,'arguments':{},'final_status':'clarification','write_calls':0}

    def mock_provider(provider, model, base_url, api_key, cap, purpose, *args):
        async def generate(messages, **kwargs):
            return LLMResult(content=json.dumps(planned(item) if purpose == 'agent_planner' else GOOD_VERDICT))
        return SimpleNamespace(generate=generate)

    monkeypatch.setattr('app.providers.registry.get_llm', registry_get_llm)
    monkeypatch.setattr('app.providers.registry._raw_llm', mock_provider)
    runtime = deepcopy(RUNTIME)
    runtime.update(llm_provider='dev', llm_model=candidate)
    runtime['eval_judge_runtime'].update(llm_provider='dev', llm_model='grok-4.7')
    result = await module.run_agent_scenarios(Session(), task_id=uuid.uuid4(), cases=[item],
        runtime_settings=runtime, quality_config={'judge_policy': policy},
        on_case_completed=AsyncMock())
    assert result['cases'][0]['quality']['status'] == 'passed'
    assert result['quality']['status'] == 'passed'
    assert result['quality']['independent_judge'] is False
    assert result['quality']['approved_judge_pair'] is True
