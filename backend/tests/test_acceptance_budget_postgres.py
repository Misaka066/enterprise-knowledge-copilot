"""Opt-in真实PG：跨日期/进程会话总额、串行锁、不可提升/删除护栏。"""
import asyncio
import os
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
import pytest
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.exc import DBAPIError
from app.models.user import User
from app.models.workspace import Workspace
from app.models.model_cost import ModelCostBucket, ModelCostEntry
from app.models.acceptance_budget import WorkspaceAcceptanceBudget
from app.services.acceptance_budget_service import guard_acceptance_budget


@pytest.mark.asyncio
async def test_persisted_cross_day_serial_cap():
    url=os.getenv('TEST_ACCEPTANCE_DATABASE_URL','')
    if not url or 'test' not in url.rsplit('/',1)[-1]:
        pytest.skip('isolated TEST_ACCEPTANCE_DATABASE_URL required')
    engine=create_async_engine(url)
    sessions=async_sessionmaker(engine,expire_on_commit=False)
    wid=uuid.uuid4()
    def row(day,cost,status='settled'):
        return ModelCostEntry(workspace_id=wid,expires_at=datetime(2100,1,1,tzinfo=timezone.utc),budget_date=day,purpose='acceptance',provider='dev',model='test',input_bytes=1,max_output_tokens=1,reserved_cost=Decimal(cost),actual_cost=Decimal(cost) if status=='settled' else 0,status=status)
    try:
        async with sessions() as db:
            u=User(email=f'{wid}@example.com',hashed_password='!')
            db.add(u)
            await db.flush()
            db.add(Workspace(id=wid,name='acceptance test',owner_id=u.id))
            await db.flush()
            for d in [date(2001,1,1),date(2001,1,2)]:
                if not await db.get(ModelCostBucket,d):
                    db.add(ModelCostBucket(budget_date=d,spent_cost=0,reserved_cost=0))
            db.add(WorkspaceAcceptanceBudget(workspace_id=wid,cap_usd=Decimal(5)))
            await db.flush()
            db.add_all([row(date(2001,1,1),'2'),row(date(2001,1,2),'2.5')])
            await db.commit()
        async with sessions() as first, sessions() as second:
            async with first.begin():
                await guard_acceptance_budget(first,wid,Decimal('.5'))
                async def reserve_second():
                    async with second.begin():
                        await guard_acceptance_budget(second,wid,Decimal('.5'))
                task=asyncio.create_task(reserve_second())
                await asyncio.sleep(.05)
                assert not task.done()
                first.add(row(date(2001,1,2),'.5','reserved'))
            with pytest.raises(RuntimeError,match='call_pending'):
                await task
        async with sessions() as db:
            with pytest.raises(DBAPIError):
                async with db.begin():
                    c=await db.get(WorkspaceAcceptanceBudget,wid)
                    c.cap_usd=Decimal('5.1')
                    await db.flush()
            with pytest.raises(DBAPIError):
                async with db.begin():
                    c=await db.get(WorkspaceAcceptanceBudget,wid)
                    await db.delete(c)
                    await db.flush()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_performance_reservations_are_atomic_and_purpose_immutable():
    url = os.getenv('TEST_ACCEPTANCE_DATABASE_URL', '')
    if not url or 'test' not in url.rsplit('/', 1)[-1]:
        pytest.skip('isolated TEST_ACCEPTANCE_DATABASE_URL required')
    from app.services.acceptance_budget_service import budget_snapshot
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    wid, other_wid, day = uuid.uuid4(), uuid.uuid4(), date(2002, 1, 1)
    def entry(value, status='reserved'):
        return ModelCostEntry(workspace_id=wid, expires_at=datetime(2100,1,1,tzinfo=timezone.utc),
                              budget_date=day, purpose='performance-test', provider='dev', model='test',
                              input_bytes=1, max_output_tokens=1, reserved_cost=Decimal(value),
                              actual_cost=Decimal(value) if status == 'settled' else 0, status=status)
    try:
        async with sessions() as db:
            u = User(email=f'{wid}@test.invalid', hashed_password='!')
            db.add(u)
            await db.flush()
            db.add(Workspace(id=wid, name='performance cap test', owner_id=u.id))
            await db.flush()
            db.add(Workspace(id=other_wid, name='immutable scope target', owner_id=u.id))
            await db.flush()
            if not await db.get(ModelCostBucket, day):
                db.add(ModelCostBucket(budget_date=day, spent_cost=0, reserved_cost=0))
            db.add(WorkspaceAcceptanceBudget(workspace_id=wid, purpose='performance', cap_usd=Decimal('10')))
            await db.flush()
            db.add_all([entry('2', 'settled'), entry('2')])
            await db.commit()
        async def reserve():
            try:
                async with sessions() as db, db.begin():
                    await guard_acceptance_budget(db, wid, Decimal('2.5'))
                    db.add(entry('2.5'))
                return 'reserved'
            except RuntimeError as exc:
                return str(exc)
        outcomes = await asyncio.gather(reserve(), reserve(), reserve())
        assert outcomes.count('reserved') == 2
        assert outcomes.count('acceptance_budget_exceeded') == 1
        async with sessions() as db:
            snapshot = await budget_snapshot(db, wid)
            assert Decimal(snapshot['total_usd']) == 9
            assert snapshot['purpose'] == 'performance' and snapshot['pending'] == 3
            await db.rollback()
            async with db.begin():
                cap = await db.get(WorkspaceAcceptanceBudget, wid)
                cap.cap_usd = Decimal('8')
            for mutate in ('purpose', 'cap', 'workspace', 'delete'):
                with pytest.raises(DBAPIError):
                    async with db.begin():
                        cap = await db.get(WorkspaceAcceptanceBudget, wid)
                        if mutate == 'purpose':
                            cap.purpose, cap.cap_usd = 'quality', Decimal('4')
                        elif mutate == 'cap':
                            cap.cap_usd = Decimal('9')
                        elif mutate == 'workspace':
                            cap.workspace_id = other_wid
                        else:
                            await db.delete(cap)
                        await db.flush()
    finally:
        await engine.dispose()


async def _governed_runtime(sessions, billing_mode='per_request'):
    """真实账本测试使用隔离库内的合成批准价；没有发送模型请求。"""
    from app.models.provider_connection import ProviderConnection
    from app.models.model_price import ModelPriceQuote
    from app.services.model_price_service import quote_to_runtime, runtime_quote_key
    async with sessions() as db:
        user = User(email=f'ledger-{uuid.uuid4()}@test.invalid', hashed_password='!',
                    daily_budget_override=100)
        db.add(user)
        await db.flush()
        workspace = Workspace(name='governed ledger test', owner_id=user.id, workspace_type='evaluation')
        connection = ProviderConnection(name=str(uuid.uuid4()), kind='openai_compatible',
                                        base_url='https://provider.invalid', capabilities=['llm'],
                                        status='ready', credential_source='none')
        db.add_all([workspace, connection])
        await db.flush()
        quote = ModelPriceQuote(provider_connection_id=connection.id, capability='llm', model='ledger-test',
                                billing_mode=billing_mode, source_type='manual', fingerprint=uuid.uuid4().hex,
                                status='approved', request_price_usd=Decimal('2.5'),
                                input_price_usd=Decimal('1000000'), output_price_usd=Decimal('1000000'),
                                cache_write_price_usd=Decimal('2000000'))
        db.add(quote)
        await db.flush()
        db.add(WorkspaceAcceptanceBudget(workspace_id=workspace.id, purpose='performance', cap_usd=10))
        await db.commit()
        return user.id, workspace.id, {
            'workspace_id': str(workspace.id), 'llm_provider': 'openai', 'llm_model': 'ledger-test',
            'llm_connection_id': str(connection.id), 'max_daily_model_cost': 0,
            'workspace_daily_budget': 0, 'approved_price_quotes': {
                runtime_quote_key(connection.id, 'ledger-test', 'llm'): quote_to_runtime(quote)}}


@pytest.mark.asyncio
async def test_real_ledger_concurrent_reservations_survive_day_and_engine_restart():
    from datetime import timedelta
    from app.observability.budget import reserve_model_cost, settle_model_cost
    from app.observability.cost_context import CostAttribution, set_cost_attribution, reset_cost_attribution
    from app.services.acceptance_budget_service import budget_snapshot
    url = os.getenv('TEST_ACCEPTANCE_DATABASE_URL', '')
    if not url or 'test' not in url.rsplit('/', 1)[-1]:
        pytest.skip('isolated TEST_ACCEPTANCE_DATABASE_URL required')
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        user_id, wid, runtime = await _governed_runtime(sessions)
        today = datetime.now(timezone.utc)
        async def reserve(at):
            token = set_cost_attribution(CostAttribution(workspace_id=wid, user_id=user_id))
            try:
                return await reserve_model_cost(runtime_settings=runtime, purpose='generation', provider='openai',
                                                model='ledger-test', payload='', max_output_tokens=1,
                                                now=at, session_factory=sessions)
            finally:
                reset_cost_attribution(token)
        first = await reserve(today)
        assert await settle_model_cost(first, token_in=1, token_out=1, now=today, session_factory=sessions) == Decimal('2.5')
        outcomes = await asyncio.gather(*(reserve(today + timedelta(days=1)) for _ in range(4)), return_exceptions=True)
        accepted = [row for row in outcomes if not isinstance(row, BaseException)]
        rejected = [row for row in outcomes if isinstance(row, BaseException)]
        assert len(accepted) == 3
        assert len(rejected) == 1 and str(rejected[0]) == 'acceptance_budget_exceeded'
        await engine.dispose()
        engine = create_async_engine(url)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            report = await budget_snapshot(db, wid)
            assert Decimal(report['spent_usd']) == Decimal('2.5')
            assert Decimal(report['reserved_usd']) == Decimal('7.5')
            assert report['calls'] == 4 and report['pending'] == 3
        with pytest.raises(RuntimeError, match='acceptance_budget_exceeded'):
            await reserve(today + timedelta(days=1))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('missing_usage', [False, True])
async def test_real_ledger_preserves_unknown_and_actual_over_reservation(missing_usage):
    from app.observability.budget import reserve_model_cost, settle_model_cost
    from app.observability.cost_context import CostAttribution, set_cost_attribution, reset_cost_attribution
    from app.services.acceptance_budget_service import budget_snapshot
    url = os.getenv('TEST_ACCEPTANCE_DATABASE_URL', '')
    if not url or 'test' not in url.rsplit('/', 1)[-1]:
        pytest.skip('isolated TEST_ACCEPTANCE_DATABASE_URL required')
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        user_id, wid, runtime = await _governed_runtime(sessions, 'per_token')
        token = set_cost_attribution(CostAttribution(workspace_id=wid, user_id=user_id))
        try:
            async def reserve():
                return await reserve_model_cost(runtime_settings=runtime, purpose='generation', provider='openai',
                                                model='ledger-test', payload='', max_output_tokens=1,
                                                session_factory=sessions)
            reservation = await reserve()
            # JSON empty string is 2 input bytes: cache-write upper bound 2*2 + output 1 = 5.
            assert reservation.reserved_cost == Decimal('5')
            actual = await settle_model_cost(reservation,
                **({} if missing_usage else {'token_in': 8, 'token_out': 0}), session_factory=sessions)
            assert actual == Decimal('5' if missing_usage else '8')
            async with sessions() as db:
                report = await budget_snapshot(db, wid)
                assert Decimal(report['spent_usd']) == actual
                assert report['unknown'] == int(missing_usage)
                assert report['over_reserved'] == int(not missing_usage)
            with pytest.raises(RuntimeError, match='acceptance_cost_unknown' if missing_usage else 'acceptance_reservation_exceeded'):
                await reserve()
        finally:
            reset_cost_attribution(token)
    finally:
        await engine.dispose()
