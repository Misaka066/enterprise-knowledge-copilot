"""专用工作区真实验收；默认只读预检，--execute 才串行执行合成语料。"""
import argparse
import asyncio
import hashlib
import json
import uuid
from pathlib import Path
import time
import httpx

from sqlalchemy import select, text

from app.config import settings
from app.db import SessionLocal
from app.evaluation.provenance import sha256
from app.models.document import Document, DocumentVersion
from app.models.evaluation_platform import EvalDataset, EvalDatasetVersion, EvaluationTask, KnowledgeSnapshot
from app.models.ingest_job import IngestJob
from app.models.knowledge_base import KnowledgeBase
from app.models.model_cost import ModelCostEntry
from app.models.user import User
from app.services.acceptance_runtime_service import validate_acceptance_runtime
from app.services.evaluation_platform_service import (
    public_runtime, runtime_for,
    execution_identity, validate_execution_identity,
)
from scripts.acceptance_preflight import run as preflight, scoped_runtime

SUITE = Path(__file__).resolve().parents[1] / "evals/real_provider_it_ops_v1.json"
CORPUS = SUITE.with_suffix(".md")
FILENAME = "acceptance-real-provider-it-ops-v1.md"
ACCEPTANCE_WORKSPACE_ID = uuid.uuid5(uuid.NAMESPACE_URL, "rag:next16-release-20261104:acceptance")


class AcceptanceAPI:
    """真实 API 创建业务输入；队列 worker 消费，CLI 只轮询持久状态。"""
    def __init__(self, client, timeout_seconds=300):
        self.client = client
        self.timeout_seconds = timeout_seconds

    async def request(self, method, path, **kwargs):
        response = await self.client.request(method, path, **kwargs)
        if response.is_error:
            raise RuntimeError(f'acceptance_api_http_{response.status_code}')
        return response.json()

    async def login(self, email, password):
        session = await self.request('POST', 'auth/login', data={'username': email, 'password': password})
        self.client.headers['Authorization'] = 'Bearer ' + session['access_token']
        if session.get('csrf_token'):
            self.client.headers['X-CSRF-Token'] = session['csrf_token']

    async def require_user(self, user_id):
        actor = await self.request('GET', 'auth/me')
        if str(actor.get('id')) != str(user_id) or actor.get('is_demo'):
            raise RuntimeError('acceptance_api_actor_mismatch')

    async def wait(self, path, terminal):
        deadline = time.monotonic() + self.timeout_seconds
        while time.monotonic() < deadline:
            result = await self.request('GET', path)
            if result['status'] in terminal:
                return result
            await asyncio.sleep(.5)
        raise RuntimeError('acceptance_api_worker_timeout')


async def prepare_workspace(user_id, purpose='quality', performance_password=None):
    """固定本轮工作区身份，重复准备不重设或复制预算。"""
    from app.models.workspace import Workspace, WorkspaceMember, WorkspaceAiPolicy
    from app.models.permission import Permission
    from app.models.acceptance_budget import WorkspaceAcceptanceBudget
    from app.services.acceptance_budget_service import CAP_LIMITS
    from app.security import hash_password, verify_password, validate_new_password
    if purpose not in CAP_LIMITS:
        raise RuntimeError('acceptance_purpose_invalid')
    wid = ACCEPTANCE_WORKSPACE_ID if purpose == 'quality' else uuid.uuid5(ACCEPTANCE_WORKSPACE_ID, 'performance-v1')
    kid = uuid.uuid5(wid, "synthetic-it-ops")
    load_user_id = uuid.uuid5(wid, 'load-user-v1')
    async with SessionLocal() as db:
        user = await db.get(User, user_id)
        if not user or not user.is_active or user.is_demo or user.is_evaluation_fixture:
            raise RuntimeError("acceptance_initiator_invalid")
        # A row lock on the actual actor also serializes first-time preparation.
        await db.get(User, user_id, with_for_update=True)
        if purpose == 'performance':
            quality = await db.get(Workspace, ACCEPTANCE_WORKSPACE_ID)
            quality_cap = await db.get(WorkspaceAcceptanceBudget, ACCEPTANCE_WORKSPACE_ID)
            if not quality or quality.owner_id != user_id or not quality_cap or quality_cap.purpose != 'quality':
                raise RuntimeError('acceptance_quality_workspace_required')
        workspace = await db.get(Workspace, wid)
        if workspace:
            if workspace.owner_id != user_id or workspace.workspace_type != "evaluation":
                raise RuntimeError("acceptance_workspace_identity_conflict")
            cap = await db.get(WorkspaceAcceptanceBudget, wid)
            if not cap or cap.purpose != purpose or not await db.get(KnowledgeBase, kid):
                raise RuntimeError("acceptance_workspace_requires_review")
        else:
            db.add(Workspace(id=wid, name="Next 16 " + ('质量验收' if purpose == 'quality' else '性能验收'),
                             owner_id=user_id, workspace_type="evaluation"))
            await db.flush()
            cap = WorkspaceAcceptanceBudget(workspace_id=wid, cap_usd=CAP_LIMITS[purpose], purpose=purpose)
            db.add_all([WorkspaceMember(workspace_id=wid, user_id=user_id, role="owner"),
                        WorkspaceAiPolicy(workspace_id=wid),
                        KnowledgeBase(id=kid, name="合成 IT 验收语料", workspace_id=wid),
                        cap])
            await db.flush()
            db.add(Permission(knowledge_base_id=kid, user_id=user_id, level="owner", can_consume_ai=True))
        if purpose == 'performance':
            load_user = await db.get(User, load_user_id)
            if load_user is None:
                if not performance_password:
                    raise RuntimeError('acceptance_load_password_required')
                load_user = User(id=load_user_id, email=f'load-{wid.hex}@acceptance.example.com',
                                 hashed_password=hash_password(validate_new_password(performance_password)),
                                 display_name='性能验收只读账号', role='user', is_active=True,
                                 is_demo=False, is_evaluation_fixture=False, daily_budget_override=10)
                db.add(load_user)
                await db.flush()
                db.add_all([WorkspaceMember(workspace_id=wid, user_id=load_user.id, role='viewer'),
                            Permission(knowledge_base_id=kid, user_id=load_user.id, level='read', can_consume_ai=True)])
            else:
                membership = await db.scalar(select(WorkspaceMember).where(
                    WorkspaceMember.workspace_id == wid, WorkspaceMember.user_id == load_user_id))
                permission = await db.scalar(select(Permission).where(
                    Permission.knowledge_base_id == kid, Permission.user_id == load_user_id))
                if (not load_user.is_active or load_user.is_demo or load_user.is_evaluation_fixture
                    or load_user.role != 'user' or load_user.email != f'load-{wid.hex}@acceptance.example.com'
                    or not membership or membership.role != 'viewer'
                    or not permission or permission.level != 'read' or not permission.can_consume_ai):
                    raise RuntimeError('acceptance_load_identity_changed')
                if performance_password and not verify_password(performance_password, load_user.hashed_password):
                    raise RuntimeError('acceptance_load_credentials_changed')
        await db.commit()
        return {"status": "prepared", "purpose": purpose, "provider_calls": 0, "workspace_id": str(wid),
                "knowledge_base_id": str(kid), "user_id": str(load_user_id if purpose == 'performance' else user_id),
                "owner_user_id": str(user_id), "max_total_usd": float(cap.cap_usd),
                **({'email': load_user.email, 'workspace_role': 'viewer', 'knowledge_base_permission': 'read',
                    'can_consume_ai': True} if purpose == 'performance' else {})}


def fixed_inputs():
    suite = json.loads(SUITE.read_text())
    corpus = CORPUS.read_bytes()
    if hashlib.sha256(corpus).hexdigest() != suite["corpus"]["sha256"]:
        raise RuntimeError("acceptance_corpus_changed")
    cases = [{**case, "question_type": "refusal" if case.get("expected_outcome") == "refusal" else "text"}
             for case in suite["rag_cases"]]
    return corpus, cases, sha256(suite)


async def checked_runtime(workspace_id, user_id, kb_id, frozen=None):
    async with SessionLocal() as db:
        runtime = await scoped_runtime(db, workspace_id, user_id, kb_id)
        user, kb = await db.get(User, user_id), await db.get(KnowledgeBase, kb_id)
        await validate_acceptance_runtime(db, kb, user, runtime)
        if frozen is not None and public_runtime(runtime) != frozen:
            raise RuntimeError("acceptance_configuration_changed")
        return runtime


async def audit_costs(workspace_id, user_id, request_ids=()):
    from app.services.acceptance_budget_service import check_entries
    from decimal import Decimal
    async with SessionLocal() as db:
        # Check logical requests globally so a cost incorrectly charged outside
        # the workspace cannot disappear from the acceptance report.
        rows = list(await db.scalars(select(ModelCostEntry).where(
            (ModelCostEntry.workspace_id == workspace_id) | ModelCostEntry.request_id.in_(request_ids))))
        if any(row.workspace_id != workspace_id or row.user_id != user_id for row in rows):
            raise RuntimeError("acceptance_cost_attribution_mismatch")
        total = check_entries(rows, Decimal("0"), Decimal("5"))
        return {"total_usd": str(total), "calls": len(rows), "pending": 0,
                "attribution": "verified", "price_quote_ids": sorted({str(r.price_quote_id) for r in rows if r.price_quote_id})}


async def ledger_snapshot(workspace_id, user_id, request_ids=()):
    """失败时也保留累计费用与未知预留，不把失败包装成零调用。"""
    from decimal import Decimal
    async with SessionLocal() as db:
        rows = list(await db.scalars(select(ModelCostEntry).where(
            (ModelCostEntry.workspace_id == workspace_id) | ModelCostEntry.request_id.in_(request_ids))))
        total = sum((max(Decimal(r.actual_cost or 0), Decimal(r.reserved_cost or 0)) if r.status == "reserved"
                     else Decimal(r.actual_cost or 0) for r in rows), Decimal("0"))
        return {"total_usd": str(total), "calls": len(rows), "pending": sum(r.status == "reserved" for r in rows),
                "unknown": sum(r.charge_reason in {"missing_usage", "reservation_expired"} for r in rows),
                "attribution": "verified" if all(r.workspace_id == workspace_id and r.user_id == user_id for r in rows) else "mismatched",
                "price_quote_ids": sorted({str(r.price_quote_id) for r in rows if r.price_quote_id})}


async def ingest_synthetic(workspace_id, user_id, kb_id, corpus, api):
    async with SessionLocal() as db:
        docs = list(await db.scalars(select(Document).where(Document.knowledge_base_id == kb_id)))
        if len(docs) > 1 or any(d.filename != FILENAME for d in docs):
            raise RuntimeError("acceptance_synthetic_kb_required")
        kb = await db.get(KnowledgeBase, kb_id)
        if kb.publish_policy != "auto":
            raise RuntimeError("acceptance_auto_publish_kb_required")
        if docs:
            document = docs[0]
            versions = list(await db.scalars(select(DocumentVersion).where(DocumentVersion.document_id == document.id)))
            if len(versions) != 1 or versions[0].file_hash != hashlib.sha256(corpus).hexdigest():
                raise RuntimeError("acceptance_corpus_changed")
        document_id = document.id if docs else None
    if document_id is None:
        uploaded = await api.request('POST', f'knowledge-bases/{kb_id}/documents',
                                     files={'file': (FILENAME, corpus, 'text/markdown')})
        document_id = uuid.UUID(uploaded['id'])
    async with SessionLocal() as db:
        job = await db.scalar(select(IngestJob).where(IngestJob.document_id == document_id).order_by(IngestJob.created_at.desc()))
        if not job or job.initiating_user_id != user_id:
            raise RuntimeError("acceptance_ingest_actor_mismatch")
        if job.status not in {"pending", "running", "completed"}:
            raise RuntimeError("acceptance_ingest_requires_review")
        job_id = job.id
    result = await api.wait(f'jobs/{job_id}', {'completed', 'failed', 'cancelled'})
    if result['status'] != 'completed':
        raise RuntimeError("acceptance_ingest_incomplete")
    return document_id, job_id


def case_contract(cases):
    return [{**case, "evidence_anchors": [a.get("quote") if isinstance(a, dict) else a
                                          for a in case.get("evidence_anchors") or []]}
            for case in cases]


async def ensure_version(kb_id, user_id, name, kind, cases, snapshot_id=None, api=None):
    async with SessionLocal() as db:
        dataset = await db.scalar(select(EvalDataset).where(EvalDataset.knowledge_base_id == kb_id, EvalDataset.name == name))
        if dataset:
            versions = list(await db.scalars(select(EvalDatasetVersion).where(EvalDatasetVersion.dataset_id == dataset.id)))
            if dataset.kind != kind or len(versions) != 1:
                raise RuntimeError("acceptance_dataset_changed")
            version = versions[0]
            if kind == "rag" and (case_contract(version.cases) != case_contract(cases)
                                  or version.dataset_hash != sha256(version.cases)):
                raise RuntimeError("acceptance_dataset_changed")
            if kind == "rag" and version.snapshot_id != snapshot_id:
                raise RuntimeError("acceptance_snapshot_changed")
            return version.id
    if api is None:
        raise RuntimeError('acceptance_api_required')
    dataset = await api.request('POST', 'eval/datasets', json={'knowledge_base_id': str(kb_id),
                               'name': name, 'kind': kind, 'draft_cases': cases})
    version = await api.request('POST', f"eval/datasets/{dataset['id']}/publish",
                                json={'snapshot_id': str(snapshot_id) if snapshot_id else None})
    return uuid.UUID(version['id'])


async def execute_task(user_id, version_id, key, *, frozen_execution_identity=None, api=None):
    if api is None:
        raise RuntimeError('acceptance_api_required')
    response = await api.request('POST', 'eval/tasks', headers={'Idempotency-Key': key},
                                json={'dataset_version_id': str(version_id), 'max_cost_usd': 5, 'run_generation': True})
    async with SessionLocal() as db:
        user = await db.get(User, user_id)
        task = await db.get(EvaluationTask, uuid.UUID(response['id']))
        if task is None or task.requested_by_id != user_id:
            raise RuntimeError('acceptance_api_database_mismatch')
        if task.config.get("acceptance_mode") is not True:
            raise RuntimeError("acceptance_task_contract_missing")
        kb = await db.get(KnowledgeBase, task.knowledge_base_id)
        runtime = await runtime_for(db, kb, user)
        await validate_acceptance_runtime(db, kb, user, runtime)
        if frozen_execution_identity is not None and execution_identity(runtime) != frozen_execution_identity:
            raise RuntimeError("acceptance_execution_identity_changed")
        # Idempotent submit may return an old completed task. Apply the worker's
        # complete frozen-identity check before reusing its results.
        validate_execution_identity(task, runtime)
        task_id = task.id
        if task.status not in {"queued", "running", "completed"}:
            raise RuntimeError("acceptance_terminal_task_requires_review")
    await api.wait(f'eval/tasks/{task_id}', {'completed', 'failed', 'cancelled', 'interrupted', 'input_unavailable'})
    async with SessionLocal() as db:
        task = await db.get(EvaluationTask, task_id)
        return {"task_id": str(task.id), "status": task.status, "error": task.error,
                "results": task.results, "summary": task.summary,
                "spent_usd": str(task.spent_cost_usd), "reserved_usd": str(task.reserved_cost_usd)}


async def run(workspace_id, user_id, kb_id, execute=False, report=None, api=None):
    report = report if report is not None else {}
    report.update(await preflight(workspace_id, False, user_id, kb_id))
    if report["status"] != "ready" or not execute:
        return report
    if api is None:
        raise RuntimeError('acceptance_api_required')
    await api.require_user(user_id)
    report.update(status="running", stages=[], scope={"workspace_id": str(workspace_id), "user_id": str(user_id), "knowledge_base_id": str(kb_id)})
    request_ids = []
    lock_key = "acceptance:" + str(workspace_id)
    async with SessionLocal() as lock_db:
        locked = await lock_db.scalar(text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": lock_key})
        if not locked:
            raise RuntimeError("acceptance_runner_already_running")
        try:
            corpus, cases, suite_hash = fixed_inputs()
            runtime = await checked_runtime(workspace_id, user_id, kb_id)
            frozen = public_runtime(runtime)
            frozen_execution_identity = execution_identity(runtime)
            report.update(suite_hash=suite_hash, corpus_hash=hashlib.sha256(corpus).hexdigest(), runtime=frozen,
                          execution_identity=frozen_execution_identity)
            if settings.eval_max_cost_usd <= 0:
                raise RuntimeError("acceptance_eval_cost_limit_required")
            _, job_id = await ingest_synthetic(workspace_id, user_id, kb_id, corpus, api)
            request_ids.append(str(job_id))
            report["stages"].append({"kind": "ingest", "job_id": str(job_id), "status": "completed"})
            report["ledger"] = await audit_costs(workspace_id, user_id, request_ids)
            async with SessionLocal() as db:
                name = "acceptance-" + suite_hash[:12]
                snapshots = list(await db.scalars(select(KnowledgeSnapshot).where(KnowledgeSnapshot.knowledge_base_id == kb_id, KnowledgeSnapshot.name == name)))
                if len(snapshots) > 1:
                    raise RuntimeError("acceptance_snapshot_changed")
                snapshot_id = snapshots[0].id if snapshots else None
            if snapshot_id is None:
                snapshot = await api.request('POST', 'data/snapshots', json={'knowledge_base_id': str(kb_id), 'name': name})
                snapshot_id = uuid.UUID(snapshot['id'])
            for kind, selected in (("pilot", cases[:1]), ("rag", cases), ("agent_contract", [])):
                await checked_runtime(workspace_id, user_id, kb_id, frozen)
                dataset_kind = "agent_contract" if kind == "agent_contract" else "rag"
                version_id = await ensure_version(kb_id, user_id, f"acceptance-{suite_hash[:12]}-{kind}", dataset_kind,
                                                  selected, None if kind == "agent_contract" else snapshot_id, api)
                result = await execute_task(user_id, version_id, f"acceptance:{suite_hash}:{kind}",
                                            frozen_execution_identity=frozen_execution_identity, api=api)
                request_ids.append(result["task_id"])
                report["stages"].append({"kind": kind, "version_id": str(version_id), **result})
                report["ledger"] = await audit_costs(workspace_id, user_id, request_ids)
                report["provider_calls"] = report["ledger"]["calls"]
                if result["status"] != "completed":
                    report["status"] = "incomplete"
                    return report
            if execution_identity(await checked_runtime(workspace_id, user_id, kb_id, frozen)) != frozen_execution_identity:
                raise RuntimeError("acceptance_execution_identity_changed")
            rag, agent = report["stages"][-2:]
            from app.services.eval_service import evaluate_gate
            combined_metrics = {**rag["summary"].get("metrics", {}), **agent["summary"].get("metrics", {}),
                                "total_cost": float(report["ledger"]["total_usd"])}
            combined_gate = evaluate_gate(combined_metrics, baseline=None)
            report["quality_gate"] = {"rag": rag["summary"].get("gate"), "agent": agent["summary"].get("gate"),
                                      "combined": combined_gate}
            report["status"] = "passed" if (combined_gate.get("status") == "passed"
                                               and agent["summary"].get("gate", {}).get("passed") is True) else "quality_failed"
            report["human_review"] = "pending"
            report["latency_sample_sufficiency"] = "insufficient_for_production_slo"
            return report
        finally:
            await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": lock_key})
            report["ledger"] = await ledger_snapshot(workspace_id, user_id, request_ids)
            report["provider_calls"] = report["ledger"]["calls"]


async def run_cli(args, result):
    if args.prepare:
        password = args.load_user_password_file.read_text().rstrip('\r\n') if args.load_user_password_file else None
        result.update(await prepare_workspace(args.user_id, args.purpose, password))
    elif not args.execute:
        result.update(await preflight(args.workspace_id, False, args.user_id, args.knowledge_base_id, args.purpose))
    else:
        async with SessionLocal() as db:
            user = await db.get(User, args.user_id)
            if not user:
                raise RuntimeError('acceptance_initiator_invalid')
            email = user.email
        async with httpx.AsyncClient(base_url=args.api_base.rstrip('/') + '/', timeout=30) as client:
            api = AcceptanceAPI(client, args.worker_timeout_seconds)
            await api.login(email, args.password_file.read_text().rstrip('\r\n'))
            await run(args.workspace_id, args.user_id, args.knowledge_base_id, True, result, api)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", type=uuid.UUID, required=True)
    for key in ("workspace-id", "knowledge-base-id"):
        parser.add_argument("--" + key, type=uuid.UUID)
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument('--purpose', choices=['quality', 'performance'], default='quality')
    parser.add_argument('--load-user-password-file', type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument('--api-base')
    parser.add_argument('--password-file', type=Path)
    parser.add_argument('--worker-timeout-seconds', type=int, default=300)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.prepare and (args.execute or args.workspace_id or args.knowledge_base_id):
        parser.error("--prepare only accepts --user-id and --output")
    if not args.prepare and (not args.workspace_id or not args.knowledge_base_id):
        parser.error("--workspace-id and --knowledge-base-id are required")
    if args.execute and (args.purpose != 'quality' or not args.api_base or not args.password_file):
        parser.error('--execute requires quality purpose, --api-base and --password-file')
    result = {}
    try:
        asyncio.run(run_cli(args, result))
    except Exception as exc:
        code = str(exc) if str(exc).startswith(("acceptance_", "eval_judge_")) else type(exc).__name__
        result.update(status="incomplete" if result.get("stages") else "blocked", error=code)
        result.setdefault("provider_calls", 0)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    raise SystemExit(0 if result.get("status") in {"prepared", "ready", "passed"} else 2)
