import uuid

import pytest

from app.evaluation.agent_contracts import SandboxTicketAdapter, fixture_ids
from app.services.agent_run_service import _SKIP_AUTOMATIC_MEMORY, suppress_agent_memory


def test_fixture_identity_is_per_run_and_stable():
    first, second = uuid.uuid4(), uuid.uuid4()
    assert fixture_ids(first) == fixture_ids(first)
    assert set(fixture_ids(first)).isdisjoint(fixture_ids(second))
    assert len(set(fixture_ids(first))) == 3


def test_memory_suppression_restores_on_failure():
    assert not _SKIP_AUTOMATIC_MEMORY.get()
    with pytest.raises(RuntimeError), suppress_agent_memory():
        assert _SKIP_AUTOMATIC_MEMORY.get()
        raise RuntimeError("cancel")
    assert not _SKIP_AUTOMATIC_MEMORY.get()


@pytest.mark.asyncio
async def test_sandbox_adapters_never_share_writes():
    first, second = SandboxTicketAdapter(), SandboxTicketAdapter()
    ticket = await first.create_ticket(idempotency_key="a", summary="合成工单")
    assert ticket["provider"] == "evaluation-sandbox"
    assert ticket["key"].startswith("EVAL-")
    assert len(first.write_calls) == 1
    assert second.write_calls == []
    assert (await second.get_ticket(ticket_key="EVAL-0001"))["provider"] == "evaluation-sandbox"


@pytest.mark.asyncio
async def test_runner_preserves_billing_identity_and_cleans_on_cancel(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.evaluation import agent_contracts as module
    from app.observability.cost_context import (
        CostAttribution, current_cost_attribution, reset_cost_attribution, set_cost_attribution,
    )
    task_id = uuid.uuid4()
    fixture_actor = SimpleNamespace(id=uuid.uuid4())
    fixture_kb = SimpleNamespace(id=uuid.uuid4(), workspace_id=uuid.uuid4())
    monkeypatch.setattr(module, "_create_fixture", AsyncMock(return_value=(fixture_actor, fixture_kb)))
    cleanup = AsyncMock()
    monkeypatch.setattr(module, "cleanup_agent_fixtures", cleanup)
    db = SimpleNamespace(rollback=AsyncMock())
    caller = CostAttribution(user_id=uuid.uuid4(), workspace_id=uuid.uuid4(), logical_request_key=str(task_id))
    token = set_cost_attribution(caller)
    async def stop_at_checkpoint(item):
        assert current_cost_attribution() == caller
        assert item["kind"] == "fallback_planning"
        raise RuntimeError("evaluation_task_cancelled")
    try:
        with pytest.raises(RuntimeError, match="evaluation_task_cancelled"):
            await module.run_agent_contracts(db, task_id=task_id, runtime_settings={}, on_case_completed=stop_at_checkpoint)
        assert current_cost_attribution() == caller
        db.rollback.assert_awaited_once()
        cleanup.assert_awaited_once_with(db, task_id)
    finally:
        reset_cost_attribution(token)


@pytest.mark.asyncio
async def test_offline_planner_emits_current_validated_contract():
    from app.agent.planner import _planner_messages, parse_agent_plan
    from app.providers.dev import DevLLM

    for question, expected in (
        ('查一下 VPN 首次接入要求', 'search_knowledge'),
        ('查询工单 IT-101 的状态', 'get_ticket'),
        ('帮我创建 VPN 无法连接的故障工单', 'create_ticket'),
        ('更新 IT-101，标记为已解决', 'update_ticket'),
    ):
        result = await DevLLM().generate(_planner_messages(question))
        plan = parse_agent_plan(result.content, question=question, strict=True)
        assert plan.steps[0].tool == expected
