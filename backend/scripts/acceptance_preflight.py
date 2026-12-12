"""专用验收预算设置与只读预检；默认不写入、不发起Provider调用。"""
import argparse
import asyncio
import json
import uuid
from decimal import Decimal
from pathlib import Path
from sqlalchemy import select
from app.db import SessionLocal
from app.models.acceptance_budget import WorkspaceAcceptanceBudget
from app.models.provider_connection import ProviderConnection
from app.models.model_price import ModelPriceQuote
from app.services.settings_service import get_effective_settings
from app.services.eval_service import independent_judge_runtime, model_family
from app.models.user import User
from app.models.knowledge_base import KnowledgeBase
from app.deps import require_kb_ai_consume
from app.services.workspace_service import require_workspace_role, MANAGE_ROLES
from app.services.workspace_ai_policy import resolve_workspace_runtime_settings
from app.services.acceptance_runtime_service import approved_route
from app.services.acceptance_budget_service import CAP_LIMITS


async def scoped_runtime(db, workspace_id, user_id, knowledge_base_id, purpose='quality'):
    """按实际发起人校验消费授权，再解析工作区策略；不提交隐式策略创建。"""
    user = await db.get(User, user_id)
    kb = await db.get(KnowledgeBase, knowledge_base_id)
    if (user is None or not user.is_active or user.is_demo
            or user.is_evaluation_fixture):
        raise RuntimeError('acceptance_initiator_invalid')
    if kb is None or kb.workspace_id != workspace_id:
        raise RuntimeError('acceptance_workspace_scope_mismatch')
    await require_workspace_role(db, workspace_id, user.id,
                                 MANAGE_ROLES if purpose == 'quality' else ('owner', 'admin', 'member', 'viewer'))
    await require_kb_ai_consume(kb.id, user, db)
    runtime, state = await resolve_workspace_runtime_settings(
        db, workspace_id, await get_effective_settings(db)
    )
    if state.get('state') in {'circuit_open', 'fallback_unavailable'}:
        raise RuntimeError('acceptance_workspace_consumption_disabled')
    from app.services.evaluation_platform_service import evaluation_runtime
    return await evaluation_runtime(db, runtime) if purpose == 'quality' else runtime


async def run(workspace_id, enable, user_id, knowledge_base_id, purpose='quality'):
    if purpose not in CAP_LIMITS:
        raise RuntimeError('acceptance_purpose_invalid')
    checks = []
    async with SessionLocal() as db:
        # 授权在显式绑定之前完成；失权、跨工作区或禁用消费不得改变预算配置。
        runtime = await scoped_runtime(db, workspace_id, user_id, knowledge_base_id, purpose)
        user = await db.get(User, user_id)
        kb = await db.get(KnowledgeBase, knowledge_base_id)
        from app.services.acceptance_runtime_service import validate_acceptance_scope, validate_acceptance_runtime
        await validate_acceptance_scope(db, kb, user)
        checks.append({'code': 'workspace_initiator_authorized', 'passed': True})
        if enable:
            if purpose != 'quality':
                raise RuntimeError('acceptance_performance_requires_prepare')
            # 仅显式CLI绑定，已有护栏不删除重设，历史费用始终计入。
            cap = await db.get(WorkspaceAcceptanceBudget, workspace_id)
            if cap is None:
                db.add(WorkspaceAcceptanceBudget(workspace_id=workspace_id, cap_usd=Decimal('5')))
                await db.commit()
        cap = await db.get(WorkspaceAcceptanceBudget, workspace_id)
        checks.append({'code':'acceptance_budget_bound','passed':cap is not None and cap.purpose == purpose and cap.cap_usd <= CAP_LIMITS[purpose]})
        connections = list(await db.scalars(select(ProviderConnection).where(ProviderConnection.status=='ready', ProviderConnection.kind!='dev')))
        prices = list(await db.scalars(select(ModelPriceQuote).where(ModelPriceQuote.status=='approved')))
        for capability in ('llm', 'embedding'):
            checks.append({'code': f'approved_real_{capability}',
                           'passed': approved_route(runtime, capability, connections, prices)})
        if purpose == 'quality':
            try:
                judge = independent_judge_runtime(runtime)
                independent = model_family(str(judge.get('llm_model') or '')) != model_family(str(runtime.get('llm_model') or '')) and judge.get('llm_provider') != 'dev'
                checks.append({'code':'independent_judge','passed':independent})
                checks.append({'code': 'approved_judge_connection_identity',
                               'passed': approved_route(judge, 'llm', connections, prices)})
            except Exception as exc:
                checks.append({'code':'independent_judge','passed':False,'reason':str(exc) if str(exc).startswith('eval_judge_') else type(exc).__name__})
        try:
            ledger = await validate_acceptance_runtime(db, kb, user, runtime, purpose)
            checks.append({'code': 'acceptance_worker_runtime_validated', 'passed': True})
        except Exception as exc:
            ledger = None
            checks.append({'code': 'acceptance_worker_runtime_validated', 'passed': False,
                           'reason': str(exc) if str(exc).startswith(('acceptance_', 'eval_judge_')) else type(exc).__name__})
    return {'status':'ready' if all(c['passed'] for c in checks) else 'blocked', 'purpose': purpose,
            'max_total_usd':float(CAP_LIMITS[purpose]),'provider_calls':0,'checks':checks, 'ledger': ledger}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace-id', type=uuid.UUID, required=True)
    parser.add_argument('--user-id', type=uuid.UUID, required=True)
    parser.add_argument('--knowledge-base-id', type=uuid.UUID, required=True)
    parser.add_argument('--enable-budget', action='store_true')
    parser.add_argument('--purpose', choices=list(CAP_LIMITS), default='quality')
    parser.add_argument('--output',type=Path, required=True)
    args=parser.parse_args()
    try:
        result=asyncio.run(run(args.workspace_id,args.enable_budget,args.user_id,args.knowledge_base_id,args.purpose))
    except Exception as exc:
        result={'status':'blocked','provider_calls':0,'checks':[{'code':'database_or_configuration_unavailable','passed':False,'error_type':type(exc).__name__, 'reason': str(exc) if str(exc).startswith('acceptance_') else 'unavailable'}]}
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    raise SystemExit(0 if result['status']=='ready' else 2)
