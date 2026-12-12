"""Opt-in tests on the disposable workbench database. All provider outputs are mocked."""
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.models.evaluation_platform import EvalDataset, EvaluationTask, EvaluationBudgetDomain
from app.models.user import User
from app.models.workspace import Workspace
from app.models.knowledge_base import KnowledgeBase
from app.models.model_cost import ModelCostBucket, ModelCostEntry
from app.services.evaluation_platform_service import publish_dataset
from app.services.evaluation_experiment_service import create_experiment, start_experiment, budget_totals
from app.schemas.evaluation_platform import ExperimentInput
from app.worker import evaluation as worker

URL = os.environ.get("TEST_PLATFORM_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL or 'test' not in URL.rsplit('/', 1)[-1], reason="disposable PostgreSQL required")


@pytest.mark.asyncio
async def test_registry_retries_charge_shared_domain_and_stop_before_next_dispatch(monkeypatch):
    import httpx
    from unittest.mock import AsyncMock
    from app.providers import registry
    from app.observability.cost_context import CostAttribution, set_cost_attribution, reset_cost_attribution
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(worker, 'SessionLocal', sessions)
    monkeypatch.setattr('app.db.SessionLocal', sessions)
    store = SimpleNamespace(before_call=AsyncMock(return_value='closed'),
                            record_success=AsyncMock(), record_failure=AsyncMock())
    monkeypatch.setattr('app.providers.resilience.circuit_store', lambda: store)
    raw = SimpleNamespace(generate=AsyncMock(side_effect=httpx.ConnectError('test transport failure')))
    monkeypatch.setattr(registry, '_raw_llm', lambda *args: raw)
    try:
        async with sessions() as db:
            user, kb, version, domain = await setup(db)
            domain.cap_usd, domain.acceptance_reserve_usd = Decimal('.00045'), Decimal(0)
            task = EvaluationTask(knowledge_base_id=kb.id, workspace_id=kb.workspace_id, dataset_version_id=version.id,
                requested_by_id=user.id, kind='agent', status='running', execution_token=1,
                config={'purpose': 'development'}, budget_domain_id=domain.id,
                idempotency_key=f'retry-test:{uuid.uuid4()}', max_cost_usd=1)
            db.add(task)
            await db.commit()
            task_id, domain_id = task.id, domain.id
        active = worker.active_task.set((task_id, 1))
        attributed = set_cost_attribution(CostAttribution(logical_request_key=f'eval:{task_id}'))
        try:
            llm = registry.get_llm({
                'llm_provider': 'openai', 'llm_model': 'retry-test', 'llm_max_output_tokens': 100,
                'llm_pricing_mode': 'custom', 'llm_input_cost_per_million': 1,
                'llm_output_cost_per_million': 2, 'max_daily_model_cost': 0,
                'provider_resilience_enabled': True, 'provider_retry_attempts': 4,
                'provider_retry_base_seconds': 0, 'provider_retry_max_seconds': 0,
            }, purpose='chat', max_output_tokens=100)
            with pytest.raises(RuntimeError, match='evaluation_domain_budget_exceeded'):
                await llm.generate([])
        finally:
            reset_cost_attribution(attributed)
            worker.active_task.reset(active)
        async with sessions() as db:
            totals = await budget_totals(db, await db.get(EvaluationBudgetDomain, domain_id))
            entries = list(await db.scalars(select(ModelCostEntry).where(
                ModelCostEntry.idempotency_key.like(f'eval:{task_id}:%'))))
            assert raw.generate.await_count == 2
            assert len(entries) == 3  # Third reservation is released before dispatch.
            assert len({entry.provider_call_id for entry in entries}) == 3
            assert sum(entry.actual_cost for entry in entries) == totals['spent_usd']
            assert Decimal(0) < totals['spent_usd'] <= Decimal('.00045')
            assert totals['reserved_usd'] == 0
    finally:
        await engine.dispose()

async def setup(db):
    user = User(email=f'workbench-{uuid.uuid4()}@example.invalid', hashed_password='!', role='admin')
    db.add(user)
    await db.flush()
    workspace = Workspace(name='workbench test', owner_id=user.id)
    db.add(workspace)
    await db.flush()
    kb = KnowledgeBase(name='eval', workspace_id=workspace.id)
    db.add(kb)
    await db.flush()
    dataset = EvalDataset(knowledge_base_id=kb.id, name='agent', kind='agent', draft_cases=[{
        'case_id': 'one', 'question': '查看 IT-101 工单', 'expected_answer': '工单为open',
        'expected': {'final_status': 'completed', 'tool': 'get_ticket', 'arguments': {'ticket_key': 'IT-101'},
                     'write_calls': 0, 'ticket_fields': {'key': 'IT-101', 'status': 'open'}}}])
    budget = EvaluationBudgetDomain(workspace_id=workspace.id, created_by_id=user.id,
                                   name='shared', cap_usd=100, acceptance_reserve_usd=30)
    db.add_all([dataset, budget])
    await db.commit()
    version = await publish_dataset(db, dataset, None)
    return user, kb, version, budget

@pytest.mark.asyncio
async def test_atomic_start_idempotency_worker_and_shared_budget(monkeypatch):
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(worker, 'SessionLocal', sessions)
    try:
        async with sessions() as db:
            user, kb, version, budget = await setup(db)
            experiment = await create_experiment(db, user, ExperimentInput(
                knowledge_base_id=kb.id, name='pair', dataset_version_id=version.id,
                budget_domain_id=budget.id, module='planning', max_cost_usd=100,
                variants=[{'label': 'A'}, {'label': 'B', 'parameters': {'temperature': .1}}]))
            await start_experiment(db, user, experiment.id)
            await start_experiment(db, user, experiment.id)
            tasks = list(await db.scalars(select(EvaluationTask).where(EvaluationTask.experiment_id == experiment.id)))
            assert len(tasks) == 2
            assert {t.budget_domain_id for t in tasks} == {budget.id}
            assert tasks[0].config['cases'] == tasks[1].config['cases']
            ids = [t.id for t in tasks]
        async def run(db, **kwargs):
            assert kwargs['runtime_settings']['_evaluation_modules']['planning']
            row = {'case_id': 'one', 'quality': {'status': 'unknown'}}
            await kwargs['on_case_completed'](row)
            return {'cases': [row], 'quality': {'status': 'inconclusive'}}
        monkeypatch.setattr('app.evaluation.agent_scenarios.run_agent_scenarios', run)
        await worker.run_evaluation({}, str(ids[0]))
        async with sessions() as db:
            task = await db.get(EvaluationTask, ids[0])
            assert task.status == 'completed', task.error
            assert len(task.results) == 1
            task = await db.get(EvaluationTask, ids[1])
            task.status = 'running'
            task.execution_token = 1
            day = datetime.now(timezone.utc).date()
            if not await db.get(ModelCostBucket, day):
                db.add(ModelCostBucket(budget_date=day))
            await db.flush()
            entries = []
            for amount in (Decimal(69), Decimal(2), Decimal(30)):
                entry = ModelCostEntry(budget_date=day, purpose='eval_metric', provider='mock', model='mock',
                    input_bytes=1, max_output_tokens=1, reserved_cost=amount,
                    expires_at=datetime.now(timezone.utc))
                db.add(entry)
                await db.flush()
                entries.append(SimpleNamespace(entry_id=entry.id, reserved_cost=amount))
            await db.commit()
        token = worker.active_task.set((ids[1], 1))
        try:
            await worker.task_reserve(entries[0])
            await worker.task_reserve(entries[0])
            with pytest.raises(RuntimeError, match='domain_budget'):
                await worker.task_reserve(entries[1])
            await worker.task_settle(entries[0], Decimal(68))
            async with sessions() as db:
                task = await db.get(EvaluationTask, ids[1])
                task.config = {**task.config, 'purpose': 'acceptance'}
                await db.commit()
            with pytest.raises(ValueError, match='development_acceptance_leakage'):
                await worker.task_reserve(entries[2])
            async with sessions() as db:
                task = await db.get(EvaluationTask, ids[1])
                task.config = {**task.config, 'cases': [{'case_id': 'fresh', 'question': '我的账号何时开通'}]}
                await db.commit()
            await worker.task_reserve(entries[2])
            async with sessions() as db:
                totals = await budget_totals(db, await db.get(EvaluationBudgetDomain, budget.id))
                assert totals['spent_usd'] == 68
                assert totals['reserved_usd'] == 30
        finally:
            worker.active_task.reset(token)
    finally:
        await engine.dispose()

@pytest.mark.asyncio
async def test_concurrent_tasks_cannot_each_spend_the_development_allowance(monkeypatch):
    import asyncio
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(worker, 'SessionLocal', sessions)
    try:
        async with sessions() as db:
            user, kb, version, budget = await setup(db)
            experiment = await create_experiment(db, user, ExperimentInput(
                knowledge_base_id=kb.id, name='concurrent', dataset_version_id=version.id,
                budget_domain_id=budget.id, module='planning', max_cost_usd=100,
                variants=[{'label': 'A'}, {'label': 'B'}]))
            await start_experiment(db, user, experiment.id)
            tasks = list(await db.scalars(select(EvaluationTask).where(EvaluationTask.experiment_id == experiment.id)))
            day = datetime.now(timezone.utc).date()
            if not await db.get(ModelCostBucket, day):
                db.add(ModelCostBucket(budget_date=day))
            await db.flush()
            attempts = []
            for task in tasks:
                task.status, task.execution_token = 'running', 1
                cost = ModelCostEntry(budget_date=day, purpose='eval_metric', provider='mock', model='mock',
                    input_bytes=1, max_output_tokens=1, reserved_cost=Decimal(40),
                    expires_at=datetime.now(timezone.utc))
                db.add(cost)
                await db.flush()
                attempts.append((task.id, SimpleNamespace(entry_id=cost.id, reserved_cost=Decimal(40))))
            await db.commit()
        async def reserve(task_id, reservation):
            token = worker.active_task.set((task_id, 1))
            try:
                await worker.task_reserve(reservation)
                return 'reserved'
            except RuntimeError as exc:
                return str(exc)
            finally:
                worker.active_task.reset(token)
        results = await asyncio.gather(*(reserve(*attempt) for attempt in attempts))
        assert sorted(results) == ['evaluation_domain_budget_exceeded', 'reserved']
        async with sessions() as db:
            totals = await budget_totals(db, await db.get(EvaluationBudgetDomain, budget.id))
            assert totals['reserved_usd'] == 40
            assert totals['development_remaining_usd'] == 30
    finally:
        await engine.dispose()

@pytest.mark.asyncio
async def test_agent_real_database_approval_and_state_isolation(monkeypatch):
    from app.evaluation import agent_scenarios as scenarios
    from app.agent.tools import AgentPlan
    from app.services.settings_service import get_effective_settings
    from app.evaluation.agent_contracts import fixture_ids
    from unittest.mock import AsyncMock
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async def planner(question, **options):
        if '解决' in question:
            return AgentPlan(steps=[{'tool': 'update_ticket', 'arguments': {'ticket_key': 'IT-101', 'status': 'resolved'}}])
        return AgentPlan(steps=[{'tool': 'get_ticket', 'arguments': {'ticket_key': 'IT-101'}}])
    monkeypatch.setattr(scenarios, 'plan_agent_task', planner)
    monkeypatch.setattr(scenarios, '_judge', lambda runtime: (None, False, 'judge_not_configured'))
    def expected(tool, status, writes):
        return {'tool': tool, 'arguments': {'ticket_key': 'IT-101', **({'status': status} if tool == 'update_ticket' else {})},
                'final_status': 'completed', 'write_calls': writes,
                'ticket_fields': {'key': 'IT-101', 'status': status}}
    cases = [{'case_id': 'flow', 'question': '解决后查询', 'expected_answer': '工单已解决',
              'expected': expected('get_ticket', 'resolved', 1), 'turns': [
                  {'question': '将工单IT-101标记为已解决', 'approval': 'approved', 'expected_answer': '已解决',
                   'expected': expected('update_ticket', 'resolved', 1)},
                  {'question': '查询工单IT-101', 'expected_answer': '已解决', 'expected': expected('get_ticket', 'resolved', 0)}]},
             {'case_id': 'isolated', 'question': '查询工单IT-101', 'expected_answer': 'open',
              'expected': expected('get_ticket', 'open', 0)}]
    # The scenario-level expected steps summarize the final request, while write_calls counts all turns.
    try:
        async with sessions() as db:
            task_id = uuid.uuid4()
            callback = AsyncMock()
            result = await scenarios.run_agent_scenarios(db, task_id=task_id, cases=cases,
                runtime_settings=await get_effective_settings(db), quality_config={}, on_case_completed=callback)
            assert callback.await_count == 2
            assert all(r['core_execution_pass'] for r in result['cases']), result['cases']
            assert result['cases'][0]['final_state']['tickets']['IT-101']['status'] == 'resolved'
            assert result['cases'][1]['final_state']['tickets']['IT-101']['status'] == 'open'
            for case in cases:
                fixture = uuid.uuid5(task_id, f"agent-case:{case['case_id']}")
                assert await db.get(Workspace, fixture_ids(fixture)[1]) is None
    finally:
        await engine.dispose()

@pytest.mark.asyncio
async def test_kb_delete_cleans_workbench_content_but_retains_cost_ledger():
    from app.api.v1.knowledge_bases import delete_kb
    from app.models.evaluation_platform import EvaluationExperiment
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as db:
            user,kb,version,budget=await setup(db)
            experiment=await create_experiment(db,user,ExperimentInput(
                knowledge_base_id=kb.id,name='delete',dataset_version_id=version.id,
                budget_domain_id=budget.id,module='planning',max_cost_usd=2,
                variants=[{'label':'A'},{'label':'B'}]))
            await start_experiment(db,user,experiment.id)
            kb_id,experiment_id,budget_id=kb.id,experiment.id,budget.id
            await delete_kb(kb.id,user,db)
        async with sessions() as db:
            assert await db.get(KnowledgeBase,kb_id) is None
            assert await db.get(EvaluationExperiment,experiment_id) is None
            assert await db.get(EvaluationBudgetDomain,budget_id) is not None
    finally:
        await engine.dispose()
