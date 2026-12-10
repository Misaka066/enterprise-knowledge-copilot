from decimal import Decimal
from types import SimpleNamespace
import pytest
from app.services.acceptance_budget_service import check_entries


def entry(amount, status='settled', reason=None):
    return SimpleNamespace(actual_cost=Decimal(amount), reserved_cost=Decimal(amount), status=status, charge_reason=reason)


def test_total_ignores_calendar_and_restart_and_enforces_exact_cap():
    rows = [entry('2'), entry('2.5')]
    assert check_entries(rows, Decimal('.5'), Decimal(5)) == Decimal('4.5')
    with pytest.raises(RuntimeError, match='budget_exceeded'):
        check_entries(rows, Decimal('.50001'), Decimal(5))


@pytest.mark.parametrize('row,code', [(entry('.1', 'reserved'), 'call_pending'), (entry('.1', 'charged', 'missing_usage'), 'cost_unknown'), (entry('.1','charged','reservation_expired'),'cost_unknown')])
def test_unknown_and_pending_fail_closed(row, code):
    with pytest.raises(RuntimeError,match=code):
        check_entries([row], Decimal('.1'), Decimal(5))


def test_performance_counts_pending_reservations_without_serial_rejection():
    assert check_entries([entry('2'), entry('3', 'reserved')], Decimal('5'), Decimal('10'), 'performance') == Decimal('5')
    with pytest.raises(RuntimeError, match='budget_exceeded'):
        check_entries([entry('2'), entry('3', 'reserved')], Decimal('5.01'), Decimal('10'), 'performance')
    with pytest.raises(RuntimeError, match='cost_unknown'):
        check_entries([entry('1', 'charged', 'missing_usage')], Decimal('.1'), Decimal('10'), 'performance')
    with pytest.raises(RuntimeError, match='budget_invalid'):
        check_entries([], Decimal('0'), Decimal('10'), 'quality')
    over = entry('2')
    over.reserved_cost = Decimal('1')
    with pytest.raises(RuntimeError, match='reservation_exceeded'):
        check_entries([over], Decimal('0'), Decimal('10'), 'performance')


def test_call_estimate_reserves_cache_write_upper_bound():
    from app.services.acceptance_budget_service import estimate_acceptance_calls
    import uuid
    connection_id, quote_id = uuid.uuid4(), uuid.uuid4()
    runtime = {'llm_provider': 'openai', 'llm_model': 'cache-test',
               'llm_connection_id': str(connection_id), 'approved_price_quotes': {
                   f'{connection_id}:llm:cache-test': {
                       'id': str(quote_id), 'input_price': '1', 'output_price': '2',
                       'cache_read_price': '.25', 'cache_write_price': '4'}}}
    report = estimate_acceptance_calls(runtime, [{
        'capability': 'llm', 'purpose': 'generation', 'max_calls': 2,
        'retry_attempts': 3, 'input_bytes': 100, 'max_output_tokens': 20}])
    assert Decimal(report['calls'][0]['per_call_usd']) == Decimal('.00044')
    assert Decimal(report['maximum_usd']) == Decimal('.00264')


@pytest.mark.asyncio
async def test_preflight_workspace_scope_authorization_and_policy(monkeypatch):
    from scripts import acceptance_preflight as p
    from unittest.mock import AsyncMock
    user = SimpleNamespace(id='initiator', is_active=True, is_demo=False, is_evaluation_fixture=False)
    kb = SimpleNamespace(id='kb', workspace_id='workspace')
    db = SimpleNamespace(get=AsyncMock(side_effect=[user, kb] * 5))
    role, consume = AsyncMock(), AsyncMock()
    resolve = AsyncMock(return_value=({'llm_model': 'workspace-model'}, {'state': 'primary'}))
    monkeypatch.setattr(p, 'require_workspace_role', role)
    monkeypatch.setattr(p, 'require_kb_ai_consume', consume)
    monkeypatch.setattr(p, 'get_effective_settings', AsyncMock(return_value={'llm_model': 'global-model'}))
    monkeypatch.setattr(p, 'resolve_workspace_runtime_settings', resolve)
    assert (await p.scoped_runtime(db, 'workspace', 'initiator', 'kb'))['llm_model'] == 'workspace-model'
    role.assert_awaited_once_with(db, 'workspace', 'initiator', p.MANAGE_ROLES)
    consume.assert_awaited_once_with('kb', user, db)
    kb.workspace_id = 'other'
    with pytest.raises(RuntimeError, match='scope_mismatch'):
        await p.scoped_runtime(db, 'workspace', 'initiator', 'kb')
    kb.workspace_id = 'workspace'
    consume.side_effect = RuntimeError('permission_denied')
    with pytest.raises(RuntimeError, match='permission_denied'):
        await p.scoped_runtime(db, 'workspace', 'initiator', 'kb')
    consume.side_effect = None
    resolve.return_value = ({}, {'state': 'circuit_open'})
    with pytest.raises(RuntimeError, match='consumption_disabled'):
        await p.scoped_runtime(db, 'workspace', 'initiator', 'kb')
    user.is_demo = True
    with pytest.raises(RuntimeError, match='initiator_invalid'):
        await p.scoped_runtime(db, 'workspace', 'initiator', 'kb')


def test_preflight_connection_identity_not_approved_url(monkeypatch):
    from scripts import acceptance_preflight as p
    from app.services import acceptance_runtime_service as service
    from app.services.model_price_service import quote_to_runtime, runtime_quote_key
    route = {'llm_connection_id': 'approved-id', 'llm_provider': 'real',
             'llm_base_url': 'https://same.example', 'llm_api_key': 'approved-secret', 'llm_model': 'judge'}
    connection = SimpleNamespace(id='approved-id')
    price = SimpleNamespace(id='quote', capability='llm', provider_connection_id='approved-id', model='judge',
                            billing_mode='per_token', cost_basis='provider_price', input_price_usd=1,
                            output_price_usd=2, request_price_usd=None, cache_read_price_usd=None, cache_write_price_usd=None)
    route['approved_price_quotes'] = {runtime_quote_key('approved-id', 'judge', 'llm'): quote_to_runtime(price)}
    monkeypatch.setattr(service, 'resolve_connection_runtime', lambda c, capability: route)
    assert p.approved_route(route, 'llm', [connection], [price])
    assert not p.approved_route({**route, 'llm_connection_id': None}, 'llm', [connection], [price])
    assert not p.approved_route({**route, 'llm_api_key': 'unapproved-env-secret'}, 'llm', [connection], [price])
    assert not p.approved_route({**route, 'llm_model': 'different'}, 'llm', [connection], [price])
    assert not p.approved_route({**route, 'approved_price_quotes': {}}, 'llm', [connection], [price])
