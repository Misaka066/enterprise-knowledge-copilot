"""专用验收模型连接预检/小探测；有批准价格后才允许实际 probe。"""
import argparse
import asyncio
import json
import uuid
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from app.db import SessionLocal
from app.models.user import User
from app.models.knowledge_base import KnowledgeBase
from app.models.provider_connection import ProviderConnection
from app.models.model_cost import ModelCostEntry
from app.models.acceptance_budget import WorkspaceAcceptanceBudget
from app.observability.cost_context import CostAttribution, set_cost_attribution, reset_cost_attribution
from app.providers.gateway import ProviderGateway
from app.services.acceptance_budget_service import check_entries, budget_snapshot
from app.services.acceptance_runtime_service import validate_acceptance_scope, require_release_image_digest
from app.services.workspace_service import require_workspace_role, MANAGE_ROLES
from app.deps import require_kb_permission, require_kb_ai_consume
from app.services.model_price_service import get_approved_quote, quote_to_runtime, runtime_quote_key
from app.services.provider_connection_service import resolve_connection_runtime, test_provider_connection
from app.schemas.provider_connection import ProviderConnectionTestRequest


class ScopedProbeGateway(ProviderGateway):
    def __init__(self, workspace_id, user_id, connection_id, capability, model, quote):
        self.workspace_id, self.user_id = workspace_id, user_id
        self.quote_key = runtime_quote_key(connection_id, model, capability)
        self.quote = quote_to_runtime(quote)

    async def invoke(self, operation, *, context, runtime_settings, **kwargs):
        if context.workspace_id != self.workspace_id or context.user_id != self.user_id:
            raise RuntimeError('acceptance_probe_attribution_mismatch')
        if (runtime_settings.get('approved_price_quotes') or {}).get(self.quote_key) != self.quote:
            raise RuntimeError('acceptance_probe_approved_price_changed')
        runtime = {**runtime_settings, 'workspace_id': str(self.workspace_id)}
        runtime.pop('provider_probe_fallback_price', None)
        return await super().invoke(operation, context=context, runtime_settings=runtime, **kwargs)


async def run(workspace_id, user_id, knowledge_base_id, connection_id, capability, model,
              execute=False, probe_id=None, embedding_dim=None, client=None, report=None):
    report = report if report is not None else {}
    report.update(status='blocked', provider_calls=0)
    async with SessionLocal() as db:
        user, kb = await db.get(User, user_id), await db.get(KnowledgeBase, knowledge_base_id)
        if not kb or kb.workspace_id != workspace_id:
            raise RuntimeError('acceptance_workspace_scope_mismatch')
        await validate_acceptance_scope(db, kb, user)
        await require_workspace_role(db, workspace_id, user_id, MANAGE_ROLES)
        await require_kb_permission(kb.id, user, db, levels=('owner',))
        await require_kb_ai_consume(kb.id, user, db)
        require_release_image_digest()
        cap = await db.get(WorkspaceAcceptanceBudget, workspace_id)
        if cap is None:
            raise RuntimeError('acceptance_budget_not_bound')
        entries = list(await db.scalars(select(ModelCostEntry).where(ModelCostEntry.workspace_id == workspace_id)))
        check_entries(entries, Decimal('0'), cap.cap_usd, cap.purpose)
        connection = await db.get(ProviderConnection, connection_id)
        if not connection or connection.kind in {'dev', 'ollama'} or capability not in connection.capabilities:
            raise RuntimeError('acceptance_real_connection_required')
        # Bootstrap deliberately does not require ready. A successful actual
        # probe establishes ready; approved pricing is required before that call.
        quote = await get_approved_quote(db, connection_id, model, capability)
        if quote is None:
            raise RuntimeError('acceptance_probe_approved_price_required')
        resolve_connection_runtime(connection, capability)
        report.update(status='ready_to_probe', purpose=cap.purpose, connection_id=str(connection_id),
                      capability=capability, model=model, connection_status=connection.status,
                      price_quote_id=str(quote.id), ledger=await budget_snapshot(db, workspace_id))
        if not execute:
            return report
        if probe_id is None:
            raise RuntimeError('acceptance_probe_id_required')
        token = set_cost_attribution(CostAttribution(workspace_id=workspace_id, user_id=user_id,
                                                   request_id=str(probe_id), logical_request_key=f'acceptance-probe:{probe_id}'))
        try:
            result = await test_provider_connection(db, connection, client=client,
                request=ProviderConnectionTestRequest(mode='live', capability=capability, model=model, embedding_dim=embedding_dim),
                gateway=ScopedProbeGateway(workspace_id, user_id, connection_id, capability, model, quote),
                session_factory=SessionLocal)
            await db.commit()
            report.update(status='passed' if result.status == 'ready' else 'probe_failed', connection_status=result.status)
        finally:
            reset_cost_attribution(token)
            report['ledger'] = await budget_snapshot(db, workspace_id)
            report['provider_calls'] = report['ledger']['calls'] - len(entries)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('workspace-id', 'user-id', 'knowledge-base-id', 'connection-id'):
        parser.add_argument('--' + name, type=uuid.UUID, required=True)
    parser.add_argument('--capability', choices=['llm', 'embedding', 'rerank'], required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--embedding-dim', type=int)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--probe-id', type=uuid.UUID)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.execute and args.probe_id is None:
        parser.error('--execute requires a stable --probe-id')
    result = {}
    try:
        asyncio.run(run(args.workspace_id, args.user_id, args.knowledge_base_id, args.connection_id,
                        args.capability, args.model, args.execute, args.probe_id, args.embedding_dim, report=result))
    except Exception as exc:
        result.update(status='blocked', error=str(exc) if str(exc).startswith('acceptance_') else type(exc).__name__)
        result.setdefault('provider_calls', 0)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    raise SystemExit(0 if result['status'] in {'ready_to_probe', 'passed'} else 2)
