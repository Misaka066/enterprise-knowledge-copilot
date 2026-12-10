"""真实 PG / Gateway probe 合同；HTTP 响应为本地测试替身。"""
import os
import uuid
from decimal import Decimal
import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker


@pytest.mark.asyncio
async def test_probe_bootstrap_requires_approved_quote_before_ready(monkeypatch):
    url = os.getenv('TEST_ACCEPTANCE_DATABASE_URL', '')
    if not url or 'test' not in url.rsplit('/', 1)[-1]:
        pytest.skip('disposable TEST_ACCEPTANCE_DATABASE_URL required')
    from app import db as dbmodule
    from app.config import settings
    from app.models.user import User
    from app.models.workspace import Workspace, WorkspaceMember
    from app.models.knowledge_base import KnowledgeBase
    from app.models.permission import Permission
    from app.models.acceptance_budget import WorkspaceAcceptanceBudget
    from app.models.provider_connection import ProviderConnection
    from app.models.model_price import ModelPriceQuote
    from scripts import acceptance_probe as probe
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(dbmodule, 'SessionLocal', sessions)
    monkeypatch.setattr(probe, 'SessionLocal', sessions)
    monkeypatch.setattr(settings, 'release_image_digest', 'sha256:' + 'a' * 64)
    monkeypatch.setattr(settings, 'release_source_tree_sha256', 'b' * 64)
    sent = []
    async def response(request):
        sent.append(request)
        return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'pong'}}],
                                        'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}})
    try:
        async with sessions() as db:
            user = User(email=f'probe-{uuid.uuid4()}@test.invalid', hashed_password='!', role='user')
            db.add(user)
            await db.flush()
            workspace = Workspace(name='probe test', owner_id=user.id, workspace_type='evaluation')
            db.add(workspace)
            await db.flush()
            kb = KnowledgeBase(name='probe synthetic', workspace_id=workspace.id)
            db.add(kb)
            await db.flush()
            connection = ProviderConnection(name=str(uuid.uuid4()), kind='openai_compatible', base_url='https://provider.invalid/v1',
                                            capabilities=['llm'], status='untested', credential_source='none')
            missing = ProviderConnection(name=str(uuid.uuid4()), kind='openai_compatible', base_url='https://provider.invalid/v1',
                                         capabilities=['llm'], status='untested', credential_source='none')
            db.add_all([connection, missing])
            await db.flush()
            quote = ModelPriceQuote(provider_connection_id=connection.id, capability='llm', model='gpt-probe',
                                    billing_mode='per_token', source_type='manual', fingerprint=uuid.uuid4().hex,
                                    status='approved', input_price_usd=Decimal('1'), output_price_usd=Decimal('1'))
            db.add_all([quote, WorkspaceAcceptanceBudget(workspace_id=workspace.id, cap_usd=Decimal('5'), purpose='quality'),
                        WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role='owner'),
                        Permission(knowledge_base_id=kb.id, user_id=user.id, level='owner', can_consume_ai=True)])
            await db.commit()
            args = workspace.id, user.id, kb.id, connection.id, 'llm', 'gpt-probe'
            missing_args = workspace.id, user.id, kb.id, missing.id, 'llm', 'gpt-probe'
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            checked = await probe.run(*args, client=client)
            assert checked['status'] == 'ready_to_probe' and checked['connection_status'] == 'untested'
            assert checked['provider_calls'] == 0 and not sent
            with pytest.raises(RuntimeError, match='approved_price_required'):
                await probe.run(*missing_args, execute=True, probe_id=uuid.uuid4(), client=client)
            assert not sent
            result = await probe.run(*args, execute=True, probe_id=uuid.uuid4(), client=client)
            assert result['status'] == 'passed' and result['provider_calls'] == 1
            assert result['ledger']['purpose'] == 'quality'
            assert result['ledger']['pending'] == 0 and result['ledger']['unknown'] == 0
            assert Decimal(result['ledger']['total_usd']) == Decimal('.000002')
            assert len(sent) == 1
    finally:
        await engine.dispose()
