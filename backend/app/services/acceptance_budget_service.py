"""验收总预算检查，必须在原费用预留事务内执行，先锁此行再锁日桶。"""
from decimal import Decimal
from sqlalchemy import select
from app.models.acceptance_budget import WorkspaceAcceptanceBudget
from app.models.model_cost import ModelCostEntry


CAP_LIMITS = {'quality': Decimal('5'), 'performance': Decimal('10')}


def check_entries(entries, requested: Decimal, cap: Decimal, purpose: str = 'quality') -> Decimal:
    if purpose not in CAP_LIMITS or cap <= 0 or cap > CAP_LIMITS[purpose]:
        raise RuntimeError('acceptance_budget_invalid')
    total = Decimal('0')
    for entry in entries:
        total += max(Decimal(entry.actual_cost or 0), Decimal(entry.reserved_cost or 0)) if entry.status == 'reserved' else Decimal(entry.actual_cost or 0)
        if entry.status == 'reserved' and purpose == 'quality':
            raise RuntimeError('acceptance_call_pending')
        if entry.charge_reason in {'missing_usage', 'reservation_expired'}:
            raise RuntimeError('acceptance_cost_unknown')
        if Decimal(entry.actual_cost or 0) > Decimal(entry.reserved_cost or 0):
            raise RuntimeError('acceptance_reservation_exceeded')
    if total + requested > cap:
        raise RuntimeError('acceptance_budget_exceeded')
    return total


async def guard_acceptance_budget(db, workspace_id, requested):
    if workspace_id is None:
        return
    cap = await db.scalar(select(WorkspaceAcceptanceBudget).where(
        WorkspaceAcceptanceBudget.workspace_id == workspace_id).with_for_update())
    if cap is None:
        return
    entries = list(await db.scalars(select(ModelCostEntry).where(ModelCostEntry.workspace_id == workspace_id)))
    check_entries(entries, requested, cap.cap_usd, cap.purpose)


async def budget_snapshot(db, workspace_id):
    """只读累计账本；性能调用的未决预留计入额度，不使用平均费用。"""
    cap = await db.get(WorkspaceAcceptanceBudget, workspace_id)
    if cap is None:
        raise RuntimeError('acceptance_budget_not_bound')
    rows = list(await db.scalars(select(ModelCostEntry).where(ModelCostEntry.workspace_id == workspace_id)))
    spent = sum((Decimal(row.actual_cost or 0) for row in rows if row.status != 'reserved'), Decimal('0'))
    reserved = sum((max(Decimal(row.actual_cost or 0), Decimal(row.reserved_cost or 0))
                    for row in rows if row.status == 'reserved'), Decimal('0'))
    unknown = sum(row.charge_reason in {'missing_usage', 'reservation_expired'} for row in rows)
    over_reserved = sum(Decimal(row.actual_cost or 0) > Decimal(row.reserved_cost or 0) for row in rows)
    return {'purpose': cap.purpose, 'cap_usd': str(cap.cap_usd), 'spent_usd': str(spent),
            'reserved_usd': str(reserved), 'total_usd': str(spent + reserved),
            'remaining_usd': str(max(Decimal('0'), cap.cap_usd - spent - reserved)),
            'pending': sum(row.status == 'reserved' for row in rows), 'unknown': unknown,
            'over_reserved': over_reserved, 'calls': len(rows)}


def estimate_acceptance_calls(runtime, calls):
    """按已审计的调用次数/请求上界和批准报价计算，不推断未知的分支次数。"""
    from app.observability.budget import estimate_reserved_cost, resolve_runtime_pricing, reservation_input_price
    rows, total = [], Decimal('0')
    for call in calls:
        capability = call['capability']
        if capability not in {'llm', 'embedding', 'rerank'}:
            raise ValueError('acceptance_call_capability_invalid')
        count, retries = int(call['max_calls']), int(call['retry_attempts'])
        input_bytes, output_tokens = int(call['input_bytes']), int(call['max_output_tokens'])
        if count < 1 or retries < 1 or input_bytes < 0 or output_tokens < 0:
            raise ValueError('acceptance_call_bounds_invalid')
        selected = {**runtime, f'{capability}_model': call.get('model') or runtime[f'{capability}_model']}
        provider, model = selected[f'{capability}_provider'], selected[f'{capability}_model']
        pricing = resolve_runtime_pricing(selected, provider, model, call['purpose'])
        if pricing['price_quote_id'] is None:
            raise RuntimeError('acceptance_approved_route_required')
        amount = estimate_reserved_cost(input_bytes, output_tokens, reservation_input_price(pricing), pricing['output_price'],
                                       request_price=pricing['request_price'], billing_mode=pricing['billing_mode'])
        subtotal = amount * count * retries
        total += subtotal
        rows.append({**call, 'model': model, 'price_quote_id': str(pricing['price_quote_id']),
                     'per_call_usd': str(amount), 'maximum_usd': str(subtotal)})
    return {'maximum_usd': str(total), 'calls': rows, 'basis': 'caller_audited_call_and_request_bounds'}
