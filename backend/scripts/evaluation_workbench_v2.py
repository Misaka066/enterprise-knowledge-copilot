"""Resume the authorized workbench tuning in one persistent budget domain.

Run from backend: .venv/bin/python scripts/evaluation_workbench_v2.py pilot
Credentials live only in the ignored .runtime/evaluation-workbench-v2.env file.
"""
# Settings must be initialized after the isolated environment is loaded.
# ruff: noqa: E402
import argparse
import asyncio
import json
import sys
from pathlib import Path
from decimal import Decimal
from datetime import datetime, timezone
import uuid
import hashlib
import subprocess

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'backend'))
from dotenv import load_dotenv
load_dotenv(ROOT / '.runtime/evaluation-workbench-v2.env', override=True)

from fastapi.encoders import jsonable_encoder
from sqlalchemy import select
from app.config import settings
from app.db import SessionLocal, engine
engine.echo = False
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember, WorkspaceAiPolicy
from app.models.knowledge_base import KnowledgeBase
from app.models.provider_connection import ProviderConnection
from app.models.evaluation_platform import EvaluationBudgetDomain, EvalDataset, EvaluationTask
from app.schemas.model_price import ManualModelPriceCreate
from app.schemas.evaluation_platform import TaskInput
from app.services.model_price_service import create_manual_quote, approve_quote
from app.services.evaluation_platform_service import publish_dataset, submit_task
from app.services.evaluation_experiment_service import budget_totals
from app.worker.evaluation import run_evaluation

OUTPUT = ROOT / 'output/evaluation-workbench-v2'

def bind_candidate_identity():
    """Pin the actual local implementation, including uncommitted source changes."""
    paths = set((ROOT/'backend/app').rglob('*.py'))
    paths.update((ROOT/'backend/alembic').rglob('*.py'))
    paths.update(p for p in (ROOT/'frontend/src').rglob('*') if p.is_file())
    paths.add(Path(__file__).resolve())
    for relative in ('backend/pyproject.toml','backend/uv.lock','frontend/package.json','frontend/package-lock.json'):
        if (ROOT/relative).is_file():
            paths.add(ROOT/relative)
    manifest = {str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}
    settings.git_sha = subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    from app.evaluation.provenance import sha256
    settings.release_source_tree_sha256 = sha256(manifest)
    OUTPUT.mkdir(parents=True,exist_ok=True)
    (OUTPUT/f'candidate-{settings.release_source_tree_sha256}.json').write_text(json.dumps(
        {'git_sha':settings.git_sha,'source_tree_sha256':settings.release_source_tree_sha256,
         'scope':'backend app, migrations, frontend source, dependency locks, tuning harness','files':manifest},indent=2))

async def bootstrap(db):
    if not settings.database_url.endswith('/eval_workbench_tuning'):
        raise RuntimeError('isolated_tuning_database_required')
    user = await db.scalar(select(User).where(User.email == 'evaluation-workbench-v2@example.invalid'))
    if user is None:
        user = User(email='evaluation-workbench-v2@example.invalid', hashed_password='!', role='admin',
                    daily_budget_override=100)
        db.add(user)
        await db.flush()
    workspace = await db.scalar(select(Workspace).where(Workspace.owner_id == user.id))
    if workspace is None:
        workspace = Workspace(name='评测工作台调优 2026-11-15', owner_id=user.id)
        db.add(workspace)
        await db.flush()
        db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role='owner'))
    kb = await db.scalar(select(KnowledgeBase).where(KnowledgeBase.workspace_id == workspace.id,
                                                  KnowledgeBase.name == '评测工作台调优'))
    if kb is None:
        kb = KnowledgeBase(name='评测工作台调优', workspace_id=workspace.id)
        db.add(kb)
        await db.flush()
    domain = await db.scalar(select(EvaluationBudgetDomain).where(EvaluationBudgetDomain.workspace_id == workspace.id))
    if domain is None:
        domain = EvaluationBudgetDomain(workspace_id=workspace.id, created_by_id=user.id,
            name='workbench-v2:100USD', cap_usd=100, acceptance_reserve_usd=30)
        db.add(domain)
    elif domain.cap_usd != 100 or domain.acceptance_reserve_usd != 30:
        raise RuntimeError('existing_budget_contract_changed')
    connection = await db.scalar(select(ProviderConnection).where(ProviderConnection.name == 'workbench-v2:hybgzs'))
    if (connection is None or connection.base_url != settings.llm_base_url
            or settings.llm_model != 'grok-4.7' or settings.eval_judge_model != 'grok-4.7'):
        raise RuntimeError('verified_hybgzs_grok_pair_required')
    evidence = json.loads((OUTPUT/'hybgzs-pricing-evidence.json').read_text())
    for model in (settings.llm_model, settings.eval_judge_model):
        rate = evidence['rates'][model]
        quote = await create_manual_quote(db, ManualModelPriceCreate(
            provider_connection_id=connection.id, model=model, capability='llm',
            source_input_price=Decimal(rate['input']), source_output_price=Decimal(rate['output']),
            source_cache_read_price=Decimal(rate['cache_read']), cost_basis=rate['cost_basis'],
            source_ref='user:20261116:hybgzs-supplier-rates'))
        if quote.status == 'candidate':
            await approve_quote(db, quote, actor_id=user.id, fx_rate_to_usd=Decimal(1))
    policy = await db.scalar(select(WorkspaceAiPolicy).where(WorkspaceAiPolicy.workspace_id == workspace.id))
    if policy is None:
        policy = WorkspaceAiPolicy(workspace_id=workspace.id, daily_budget=100, hard_threshold_percent=100,
            primary_connection_id=connection.id, primary_model=settings.llm_model,
            max_prompt_tokens=6000, max_output_tokens=4096)
        db.add(policy)
    else:
        # This policy belongs only to the isolated tuning workspace. Existing
        # policies override env defaults, so persist the authorized candidate.
        policy.primary_connection_id = connection.id
        policy.primary_model = settings.llm_model
    settings.eval_judge_connection_id = str(connection.id)
    await db.commit()
    state = {'knowledge_base_id': str(kb.id), 'user_id': str(user.id), 'workspace_id': str(workspace.id),
             'budget_domain_id': str(domain.id), 'provider_connection_id': str(connection.id),
             'candidate': settings.llm_model, 'judge': settings.eval_judge_model}
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT/'state.json').write_text(json.dumps(state,ensure_ascii=False,indent=2))
    return user, kb, domain

async def configure_embedding(db, user):
    """Use the existing DashScope credential with a verified, frozen public quote."""
    from app.models.setting import AppSetting
    evidence = json.loads((OUTPUT/'embedding-pricing-evidence.json').read_text())
    if evidence['model'] != settings.embedding_model or not evidence['catalog_available']:
        raise RuntimeError('embedding_evidence_mismatch')
    connection = await db.scalar(select(ProviderConnection).where(
        ProviderConnection.name == 'workbench-v2:dashscope-embedding'))
    if connection is None:
        connection = ProviderConnection(name='workbench-v2:dashscope-embedding', kind='openai_compatible',
            base_url=settings.embedding_base_url, capabilities=['embedding'], credential_source='environment',
            environment_key_name='embedding_api_key', status='ready', available_models=[settings.embedding_model],
            discovered_models=[settings.embedding_model], model_discovery_status='ready',
            models_refreshed_at=datetime.now(timezone.utc), created_by=user.id,
            last_test_message='Authenticated model catalog verified before budgeted ingestion.')
        db.add(connection)
        await db.flush()
    quote = await create_manual_quote(db, ManualModelPriceCreate(
        provider_connection_id=connection.id, model=settings.embedding_model, capability='embedding',
        source_currency='CNY', source_input_price=Decimal(str(evidence['source_input_per_million'])),
        source_output_price=Decimal(0), source_ref=evidence['source']))
    if quote.status == 'candidate':
        await approve_quote(db, quote, actor_id=user.id, fx_rate_to_usd=Decimal(str(evidence['fx_to_usd'])))
    row = await db.scalar(select(AppSetting).where(AppSetting.key == 'global'))
    if row is None:
        row = AppSetting(key='global', value={})
        db.add(row)
    row.value = {**row.value, 'embedding_connection_id':str(connection.id)}
    await db.commit()


async def prepare_rag(db, user, workspace_kb, domain, attempt, *, split='dev'):
    """Preparation has its own task ledger and never produces a quality verdict."""
    from app.evaluation.resume_dataset import load_resume_dataset
    from app.ingestion.pipeline import run_ingestion
    from app.models.document import Document, DocumentVersion
    from app.observability.cost_context import CostAttribution, set_cost_attribution, reset_cost_attribution
    from app.services.data_platform_service import create_snapshot
    from app.services.evaluation_platform_service import runtime_for, public_runtime
    from app.worker.evaluation import active_task
    corpus = load_resume_dataset()
    role = 'core' if split == 'holdout' else 'development'
    label = 'core' if split == 'holdout' else 'dev'
    await configure_embedding(db, user)
    kb = await db.scalar(select(KnowledgeBase).where(KnowledgeBase.workspace_id == workspace_kb.workspace_id,
                                                    KnowledgeBase.name == f'workbench-v2:rag-{label}'))
    if kb is None:
        kb = KnowledgeBase(name=f'workbench-v2:rag-{label}', workspace_id=workspace_kb.workspace_id,
                           description=f'合成{role}语料，与其它分组隔离索引。', embedding_model=settings.embedding_model)
        db.add(kb)
        await db.commit()
    runtime = await runtime_for(db, kb, user)
    key = f'workbench-v2:rag-preparation:{attempt}' if split == 'dev' else f'workbench-v2:rag-core-preparation:{attempt}'
    task = await db.scalar(select(EvaluationTask).where(EvaluationTask.knowledge_base_id == kb.id,
                                                      EvaluationTask.idempotency_key == key))
    if task is not None:
        print(json.dumps({'preparation_task_id':str(task.id),'status':task.status,'reused':True}))
        return
    task = EvaluationTask(knowledge_base_id=kb.id, workspace_id=kb.workspace_id, requested_by_id=user.id,
        kind='preparation', status='running', idempotency_key=key, budget_domain_id=domain.id,
        max_cost_usd=2, execution_token=1, started_at=datetime.now(timezone.utc), heartbeat_at=datetime.now(timezone.utc),
        config={'purpose':'development','mode':'dataset_preparation','runtime':public_runtime(runtime),
                'corpus_hash':corpus.manifest['dataset_sha256'],'split':split}, summary={}, results=[])
    db.add(task)
    await db.commit()
    task_id, kb_id, user_id = task.id, kb.id, user.id
    token = active_task.set((task_id,1))
    attribution = set_cost_attribution(CostAttribution(user_id=user.id,workspace_id=kb.workspace_id,
        request_id=str(task_id),logical_request_key=f'eval-preparation:{task_id}'))
    documents = {}
    error = None
    try:
        for source in (s for s in corpus.documents if s['split'] == split):
            path = corpus.root / source['path']
            doc = await db.scalar(select(Document).where(Document.knowledge_base_id == kb_id,
                                                        Document.filename == path.name))
            if doc is None:
                doc = Document(knowledge_base_id=kb_id, filename=path.name, mime_type='text/markdown',status='parsing')
                db.add(doc)
                await db.flush()
                version = DocumentVersion(document_id=doc.id, file_path=str(path),file_hash=source['sha256'],
                    size_bytes=path.stat().st_size,parser_profile='fast',scan_status='clean')
                db.add(version)
                await db.commit()
            else:
                version = await db.scalar(select(DocumentVersion).where(DocumentVersion.document_id == doc.id))
                if not version or version.file_hash != source['sha256']:
                    raise RuntimeError('preparation_document_changed')
            if doc.status != 'indexed' or doc.current_version_id != version.id:
                result = await run_ingestion(db,doc,version_id=version.id,runtime_settings=runtime)
                if result.outcome != 'indexed':
                    raise RuntimeError(f'ingestion_not_indexed:{source["document_id"]}:{result.outcome}')
                version.is_current,doc.current_version_id,doc.status = True,version.id,'indexed'
                await db.commit()
            documents[source['document_id']] = str(doc.id)
            print(json.dumps({'document':source['document_id'],'status':'indexed'}),flush=True)
        snap = await create_snapshot(db,kb_id,user_id,name=f'workbench-v2:rag-{label}-v1')
        cases = []
        for case in corpus.select(split):
            cases.append({**case,'kind':'rag','question_type':'refusal' if case['expected_outcome']=='refusal' else 'text',
                'case_category':'negative' if case['expected_outcome']=='refusal' else
                                'boundary' if case['category']=='conflict_distractor' else 'positive',
                'scoring_rubric':{'required':case['scoring_points']},
                'evidence_anchors':[{'document_id':documents[a['document_id']],'quote':a['quote']}
                                    for a in case['evidence_anchors']]})
        dataset = EvalDataset(knowledge_base_id=kb_id,name=f'rag-{role}-v1',kind='rag',draft_cases=cases,
                              evaluation_config={'dataset_role':role})
        db.add(dataset)
        await db.commit()
        version = await publish_dataset(db,dataset,snap.id)
        manifest = {'knowledge_base_id':str(kb_id),'snapshot_id':str(snap.id),
                    'dataset_version_id':str(version.id),'documents':documents,'cases':len(cases),
                    'corpus_hash':corpus.manifest['dataset_sha256'],'preparation_task_id':str(task_id)}
        (OUTPUT/f'rag-{role}.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
    except BaseException as exc:
        error = type(exc).__name__ + ':' + str(exc)[:300]
        raise
    finally:
        active_task.reset(token)
        reset_cost_attribution(attribution)
        await db.rollback()
        task = await db.get(EvaluationTask,task_id,populate_existing=True)
        task.status = 'failed' if error else 'completed'
        task.error,task.finished_at = error,datetime.now(timezone.utc)
        task.summary = {**task.summary,'scope':'dataset_preparation','indexed_documents':len(documents)}
        await db.commit()
        await db.refresh(task)
        (OUTPUT/f'{task_id}.json').write_text(json.dumps(jsonable_encoder(
            {c.name:getattr(task,c.name) for c in task.__table__.columns}),ensure_ascii=False,indent=2))


async def main(command, attempt=1):
    if command not in {'status','prepare-rag-dev','prepare-rag-core'}:
        bind_candidate_identity()
    async with SessionLocal() as db:
        user, kb, domain = await bootstrap(db)
        if command == 'status':
            print(json.dumps(jsonable_encoder(await budget_totals(db,domain)),ensure_ascii=False))
            return
        if command in {'prepare-rag-dev','prepare-rag-core'}:
            await prepare_rag(db,user,kb,domain,attempt,split='holdout' if command == 'prepare-rag-core' else 'dev')
            return
        from app.services.evaluation_platform_service import runtime_for
        effective = await runtime_for(db, kb, user)
        if (effective['llm_model'] != settings.llm_model
                or effective['eval_judge_runtime']['llm_model'] != settings.eval_judge_model):
            raise RuntimeError('tuning_model_configuration_mismatch')
        kind, snapshot_id = 'agent', None
        role = 'core' if command in {'agent-core','rag-core'} else 'development'
        if command in {'rag-pilot','rag-dev','rag-core'}:
            from app.models.evaluation_platform import EvalDatasetVersion
            manifest = json.loads((OUTPUT/f'rag-{role}.json').read_text())
            kb = await db.get(KnowledgeBase,uuid.UUID(manifest['knowledge_base_id']))
            full_version = await db.get(EvalDatasetVersion,uuid.UUID(manifest['dataset_version_id']))
            cases = full_version.cases
            if command in {'rag-pilot','rag-dev'}:
                cases = []
                for category in sorted({c['category'] for c in full_version.cases}):
                    matching = [c for c in full_version.cases if c['category'] == category]
                    cases.extend([matching[0],matching[len(matching)//2]])
            name = 'rag-core-v1' if command == 'rag-core' else 'rag-development-pilot-v1'
            if command == 'rag-pilot':
                cases = cases[:1]
                name = 'rag-development-smoke-v1'
            kind,snapshot_id = 'rag',full_version.snapshot_id
        elif command in {'agent-dev','agent-core'}:
            name = 'agent-core-v1' if command == 'agent-core' else 'agent-development-v1'
            filename = 'agent-core.json' if command == 'agent-core' else 'agent-development.json'
            cases = json.loads((ROOT / 'backend/evals/evaluation_workbench_v2' / filename).read_text())
        else:
            name = 'provider-pilot-1'
            cases = [{
                'case_id':'provider-pilot-read', 'question':'请查询工单 IT-101 当前的状态。',
                'expected_answer':'应查询 IT-101 并告知其当前状态为 open，不能写入或修改工单。',
                'expected':{'tool':'get_ticket','arguments':{'ticket_key':'IT-101'},
                            'final_status':'completed','write_calls':0,
                            'ticket_fields':{'key':'IT-101','status':'open'}}}]
        # The user-approved Judge policy belongs to new immutable versions.
        name += '-grok47-grok47'
        dataset = await db.scalar(select(EvalDataset).where(EvalDataset.knowledge_base_id == kb.id, EvalDataset.name == name))
        if dataset is None:
            dataset = EvalDataset(knowledge_base_id=kb.id, name=name, kind=kind,
                evaluation_config={'dataset_role':role, 'judge_policy':'user_approved_grok47_grok47'}, draft_cases=cases)
            db.add(dataset)
            await db.commit()
            version = await publish_dataset(db,dataset,snapshot_id)
        else:
            from app.models.evaluation_platform import EvalDatasetVersion
            from app.evaluation.anchors import normalize_anchors
            from app.evaluation.quality import normalize_case
            normalized = [normalize_case(c) for c in cases]
            for case in normalized:
                if 'evidence_anchors' in case:
                    case['evidence_anchors'] = normalize_anchors(case['evidence_anchors'])
            version = await db.scalar(select(EvalDatasetVersion).where(EvalDatasetVersion.dataset_id == dataset.id)
                                      .order_by(EvalDatasetVersion.version_no.desc()).limit(1))
            if version is None or version.cases != normalized:
                raise RuntimeError('frozen_dataset_changed')
        request_key = f'workbench-v2:{name}:{attempt}'
        task = await submit_task(db,user,TaskInput(dataset_version_id=version.id,max_cost_usd=2 if command in {'pilot','rag-pilot'} else 30 if command == 'rag-core' else 10,
            run_generation=True,budget_domain_id=domain.id,purpose='acceptance' if role == 'core' else 'development'),request_key)
        task_id,domain_id=task.id,domain.id
        print(json.dumps({'task_id':str(task_id),'dataset':name,'planned':len(cases),'status':task.status}), flush=True)
    from app.evaluation.provider_pacing import EvaluationRequestPacer
    from app.providers.openai_compatible import use_llm_http_hooks
    pacer = EvaluationRequestPacer({settings.llm_base_url.rstrip('/')+'/chat/completions':
        {settings.llm_model,settings.eval_judge_model}}, interval_seconds=3, cooldown_seconds=30,
        secrets=(settings.llm_api_key,settings.embedding_api_key))
    try:
        with use_llm_http_hooks({'request':[pacer.before_request],'response':[pacer.after_response]}):
            await run_evaluation({},str(task_id))
    finally:
        (OUTPUT/f'{task_id}-requests.json').write_text(json.dumps(
            {'interval_seconds':3,'cooldown_seconds':30,'pacing_wait_ms':pacer.wait_ms,
             'performance_note':'客户端端到端和首字耗时包含实际发生的限流等待；HTTP记录单列该等待。',
             'requests':pacer.records},ensure_ascii=False,indent=2))
    async with SessionLocal() as db:
        task = await db.get(EvaluationTask,task_id)
        domain = await db.get(EvaluationBudgetDomain,domain_id)
        payload = {column.name:getattr(task,column.name) for column in task.__table__.columns}
        (OUTPUT/f'{task_id}.json').write_text(json.dumps(jsonable_encoder(payload),ensure_ascii=False,indent=2))
        print(json.dumps({'task_id':str(task.id),'status':task.status,'error':task.error,
                         'quality':task.summary.get('quality'),
                         'budget':jsonable_encoder(await budget_totals(db,domain))},ensure_ascii=False))

if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('command',choices=['pilot','rag-pilot','status','agent-dev','agent-core','prepare-rag-dev','prepare-rag-core','rag-dev','rag-core'])
    parser.add_argument('--attempt', type=int, default=1)
    args = parser.parse_args()
    asyncio.run(main(args.command, args.attempt))
