"""Opt-in integration against an empty, migrated disposable PostgreSQL database."""
import os
import uuid
import unittest
from decimal import Decimal
from types import SimpleNamespace
from sqlalchemy import func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

DATABASE_URL = os.environ.get('TEST_PLATFORM_DATABASE_URL', '')


@unittest.skipUnless(DATABASE_URL, 'TEST_PLATFORM_DATABASE_URL is not configured')
class PlatformPostgresTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if 'test' not in DATABASE_URL.rsplit('/', 1)[-1]:
            self.skipTest('disposable test database required')
        from app.config import settings
        self.assertEqual(settings.llm_provider, "dev")
        self.assertEqual(settings.embedding_provider, "dev")
        self.engine = create_async_engine(DATABASE_URL)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_snapshot_task_and_agent_isolation(self):
        from app.models.user import User
        from app.models.workspace import Workspace
        from app.models.knowledge_base import KnowledgeBase
        from app.models.document import Document, DocumentVersion
        from app.models.chunk import Chunk
        from app.models.evaluation_platform import EvalDataset, EvaluationTask
        from app.services.data_platform_service import create_snapshot, validate_snapshot, embedding_identity
        from app.services.evaluation_platform_service import publish_dataset, submit_task
        from app.schemas.evaluation_platform import TaskInput
        from app.retrieval.keyword_search import keyword_search
        from app.retrieval.snapshot_scope import use_snapshot_versions
        from app.providers.dev import DevEmbedding
        from app.worker import evaluation as worker
        from app.evaluation.agent_contracts import _create_fixture, cleanup_agent_fixtures, run_agent_contracts, fixture_ids
        from app.observability.cost_context import CostAttribution, current_cost_attribution, set_cost_attribution, reset_cost_attribution
        self.addCleanup(setattr, worker, "SessionLocal", worker.SessionLocal)
        worker.SessionLocal = self.sessions
        async with self.sessions() as db:
            user = User(email=f'platform-{uuid.uuid4()}@example.invalid', hashed_password='!', role='admin')
            db.add(user)
            await db.flush()
            workspace = Workspace(name='platform test', owner_id=user.id)
            db.add(workspace)
            await db.flush()
            kb = KnowledgeBase(name='snapshot test', workspace_id=workspace.id)
            db.add(kb)
            await db.flush()
            document = Document(knowledge_base_id=kb.id, filename='vpn.md')
            db.add(document)
            await db.flush()
            from app.services.settings_service import get_effective_settings
            index_runtime = await get_effective_settings(db)
            versions = []
            for number, content in ((1, 'VPN old endpoint alpha'), (2, 'VPN new endpoint beta')):
                version = DocumentVersion(document_id=document.id, version_no=number, file_path=f'/unused/v{number}', file_hash=f'file{number}', normalized_text_hash=f'text{number}', index_status='indexed', quality_status='passed', is_current=number == 1, parse_metadata={'embedding_identity': embedding_identity(index_runtime)})
                db.add(version)
                await db.flush()
                vector = (await DevEmbedding().embed([content]))[0]
                db.add(Chunk(document_id=document.id, document_version_id=version.id, knowledge_base_id=kb.id, content=content, embedding=vector, fts_vector=func.to_tsvector('simple', content)))
                versions.append(version)
            document.current_version_id = versions[0].id
            await db.commit()
            snapshot = await create_snapshot(db, kb.id, user.id)
            with self.assertRaisesRegex(ValueError, "embedding_identity_mismatch"):
                await validate_snapshot(db, snapshot, {**index_runtime, "embedding_base_url": "https://different.invalid"})
            from copy import deepcopy
            from app.evaluation.provenance import sha256
            legacy = deepcopy(snapshot.manifest)
            legacy["embedding_identity"].pop("endpoint_hash")
            shadow = SimpleNamespace(manifest=legacy, content_hash=sha256(legacy), status="available", knowledge_base_id=kb.id)
            with self.assertRaisesRegex(ValueError, "embedding_identity_unverified"):
                await validate_snapshot(db, shadow, index_runtime)
            versions[0].is_current = False
            document.current_version_id = versions[1].id
            await db.flush()
            versions[1].is_current = True
            await db.commit()
            ids = await validate_snapshot(db, snapshot)
            with use_snapshot_versions(ids):
                old = await keyword_search(db, 'VPN', [kb.id], 5)
            current = await keyword_search(db, 'VPN', [kb.id], 5)
            self.assertEqual([c.document_version_id for c in old], [versions[0].id])
            self.assertEqual([c.document_version_id for c in current], [versions[1].id])
            dataset = EvalDataset(knowledge_base_id=kb.id, name='fixed', draft_cases=[{'case_id': 'vpn', 'question': 'VPN endpoint', 'expected_answer': 'alpha', 'evidence_anchors': ['VPN old endpoint alpha']}])
            db.add(dataset)
            await db.commit()
            version = await publish_dataset(db, dataset, snapshot.id)
            self.assertEqual(version.cases[0]["evidence_anchors"][0]["document_id"], str(document.id))
            self.assertIsInstance(dataset.draft_cases[0]["evidence_anchors"][0], str)
            task = await submit_task(db, user, TaskInput(dataset_version_id=version.id, max_cost_usd=2), str(uuid.uuid4()))
            self.assertEqual(task.config['cases'][0]['expected_answer'], 'alpha')
            dataset.draft_cases = []
            await db.commit()
            task_id, user_id, workspace_id = task.id, user.id, workspace.id
        await worker.run_evaluation({}, str(task_id))
        async with self.sessions() as db:
            task = await db.get(EvaluationTask, task_id)
            self.assertEqual(task.status, 'completed', task.error)
            self.assertTrue(task.results)
            self.assertEqual(task.config['cases'][0]['expected_answer'], 'alpha')
            self.assertEqual(task.spent_cost_usd, Decimal(0))
            first, second = uuid.uuid4(), uuid.uuid4()
            actor1, kb1 = await _create_fixture(db, first)
            actor2, kb2 = await _create_fixture(db, second)
            self.assertNotEqual(actor1.id, actor2.id)
            self.assertNotEqual(kb1.workspace_id, kb2.workspace_id)
            self.assertFalse(actor1.is_active)
            self.assertTrue(actor1.is_evaluation_fixture)
            from app.deps import require_kb_permission
            from fastapi import HTTPException
            with self.assertRaises(HTTPException):
                await require_kb_permission(kb2.id, actor1, db)
            await cleanup_agent_fixtures(db, first)
            self.assertIsNone(await db.get(Workspace, fixture_ids(first)[1]))
            self.assertIsNotNone(await db.get(Workspace, fixture_ids(second)[1]))
            await cleanup_agent_fixtures(db, second)
            from app.services.settings_service import get_effective_settings
            runtime = await get_effective_settings(db)
            owner = CostAttribution(user_id=user_id, workspace_id=workspace_id, logical_request_key=f'test-agent:{uuid.uuid4()}')
            token = set_cost_attribution(owner)
            outcomes = []
            async def checkpoint(item):
                self.assertEqual(current_cost_attribution(), owner)
                outcomes.append(item)
            try:
                agent_id = uuid.uuid4()
                result = await run_agent_contracts(db, task_id=agent_id, runtime_settings=runtime, on_case_completed=checkpoint)
                self.assertEqual(current_cost_attribution(), owner)
                self.assertTrue(result['cases'])
                self.assertTrue(all(item['status'] == 'passed' for item in result['cases']), result['cases'])
                self.assertIsNone(await db.get(Workspace, fixture_ids(agent_id)[1]))
            finally:
                reset_cost_attribution(token)
            builtin = EvalDataset(knowledge_base_id=kb.id, name="Agent built-in", kind="agent_contract", draft_cases=[])
            db.add(builtin)
            await db.commit()
            agent_version = await publish_dataset(db, builtin, None)
            queued = await submit_task(db, user, TaskInput(dataset_version_id=agent_version.id, max_cost_usd=2), str(uuid.uuid4()))
            queued_id = queued.id
        await worker.run_evaluation({}, str(queued_id))
        async with self.sessions() as db:
            finished = await db.get(EvaluationTask, queued_id)
            self.assertEqual(finished.status, "completed", finished.error)
            self.assertTrue(finished.results)
            self.assertTrue(finished.summary["gate"]["passed"])
            self.assertEqual(finished.requested_by_id, user_id)
            self.assertEqual(finished.workspace_id, workspace_id)
            self.assertIsNone(await db.get(Workspace, fixture_ids(queued_id)[1]))
            # A committed knowledge event freezes the post-change corpus and
            # dispatching twice creates only one task per policy/event.
            from app.models.evaluation_platform import RegressionPolicy, EvaluationEvent
            from app.services.evaluation_platform_service import record_evaluation_event
            from sqlalchemy import select
            policy = RegressionPolicy(knowledge_base_id=kb.id, version_id=version.id, snapshot_id=snapshot.id, created_by_id=user_id, enabled=True, triggers=['knowledge'], max_cost_usd=2)
            db.add(policy)
            await db.commit()
            event_key = str(uuid.uuid4())
            await record_evaluation_event(db, kb.id, 'knowledge', event_key)
            await db.commit()
            event = await db.scalar(select(EvaluationEvent).where(EvaluationEvent.identity == event_key))
            event_id, policy_id = event.id, policy.id
        await worker.process_events()
        await worker.process_events()
        async with self.sessions() as db:
            events_tasks = list(await db.scalars(select(EvaluationTask).where(EvaluationTask.idempotency_key == f'policy:{policy_id}:event:{event_id}')))
            self.assertEqual(len(events_tasks), 1)
            self.assertNotEqual(events_tasks[0].snapshot_id, snapshot.id)
            from app.models.evaluation_platform import KnowledgeSnapshot
            changed = await db.get(KnowledgeSnapshot, events_tasks[0].snapshot_id)
            self.assertEqual(changed.manifest['versions'][0]['version_id'], str(versions[1].id))
            # Real gateway reservation/settlement; no network dispatch occurs.
            budget_task = await submit_task(db, user, TaskInput(dataset_version_id=version.id, max_cost_usd=2), str(uuid.uuid4()))
            budget_task.status = 'running'
            budget_task.execution_token = 1
            await db.commit()
            budget_id = budget_task.id
            from app.services.evaluation_platform_service import runtime_for
            source_kb = await db.get(KnowledgeBase, kb.id)
            charge_runtime = await runtime_for(db, source_kb, user)
            charge_runtime.update(llm_pricing_mode='custom', llm_input_cost_per_million=1000, llm_output_cost_per_million=1000)
        from app.providers.gateway import ProviderGateway, ProviderCallContext
        from app.providers.base import LLMResult
        from app.models.model_cost import ModelCostEntry
        active = worker.active_task.set((budget_id, 1))
        billing = set_cost_attribution(CostAttribution(user_id=user_id, workspace_id=workspace_id, logical_request_key=f'budget:{budget_id}'))
        try:
            gateway = ProviderGateway()
            with self.assertRaisesRegex(RuntimeError, 'evaluation_budget_exceeded'):
                await gateway.reserve(context=ProviderCallContext.current(purpose='generation'), runtime_settings=charge_runtime, provider='openai_compatible', model='synthetic-reservation', payload='no-dispatch', max_output_tokens=3000, session_factory=self.sessions)
            reserved = await gateway.reserve(context=ProviderCallContext.current(purpose='generation'), runtime_settings=charge_runtime, provider='openai_compatible', model='synthetic-reservation', payload='no-dispatch', max_output_tokens=16, session_factory=self.sessions)
            await gateway.settle(reserved, result=LLMResult(content='synthetic', token_in=1, token_out=1), session_factory=self.sessions)
            async with self.sessions() as db:
                entry = await db.get(ModelCostEntry, reserved.entry_id)
                self.assertEqual(entry.user_id, user_id)
                self.assertEqual(entry.workspace_id, workspace_id)
                current_task = await db.get(EvaluationTask, budget_id)
                self.assertGreater(current_task.spent_cost_usd, 0)
                self.assertEqual(current_task.reserved_cost_usd, 0)
                current_task.execution_token = 2
                await db.commit()
            with self.assertRaisesRegex(RuntimeError, 'evaluation_execution_revoked'):
                await worker.guard()
            async with self.sessions() as db:
                current_task = await db.get(EvaluationTask, budget_id)
                current_task.execution_token = 1
                current_task.status = 'cancel_requested'
                await db.commit()
            with self.assertRaisesRegex(RuntimeError, 'evaluation_execution_revoked'):
                await worker.guard()
        finally:
            reset_cost_attribution(billing)
            worker.active_task.reset(active)

        # The actual delete service freezes the AFTER state, never the removed version.
        async with self.sessions() as db:
            from app.services.document_service import delete_document_with_dependencies
            from app.models.evaluation_platform import KnowledgeSnapshot
            source = await db.get(Document, document.id)
            await delete_document_with_dependencies(db, source, actor_id=user_id)
            await db.commit()
            removed = await db.scalar(select(EvaluationEvent).where(EvaluationEvent.identity == f"deleted:{document.id}"))
            frozen_id = uuid.UUID(removed.payload["snapshots"][str(policy_id)])
            empty_snapshot = await db.get(KnowledgeSnapshot, frozen_id)
            self.assertEqual(empty_snapshot.manifest["versions"], [])
            from unittest.mock import AsyncMock, patch
            capture_key = str(uuid.uuid4())
            with patch("app.services.data_platform_service.create_snapshot", new=AsyncMock(side_effect=RuntimeError("provider disabled"))):
                await record_evaluation_event(db, kb.id, "knowledge", capture_key)
                await db.commit()
            capture_event = await db.scalar(select(EvaluationEvent).where(EvaluationEvent.identity == capture_key))
            self.assertEqual(capture_event.payload["capture_errors"][str(policy_id)], "event_capture_failed")
            old_snapshot = await db.get(KnowledgeSnapshot, snapshot.id)
            with self.assertRaisesRegex(ValueError, "input_unavailable"):
                await validate_snapshot(db, old_snapshot)

    async def test_concurrent_agent_runs_and_idempotent_submission(self):
        import asyncio
        from sqlalchemy import select
        from app.models.user import User
        from app.models.workspace import Workspace
        from app.models.knowledge_base import KnowledgeBase
        from app.models.evaluation_platform import EvalDataset
        from app.schemas.evaluation_platform import TaskInput
        from app.services.evaluation_platform_service import publish_dataset, submit_task, runtime_for
        from app.evaluation.agent_contracts import run_agent_contracts, fixture_ids
        from app.observability.cost_context import CostAttribution, set_cost_attribution, reset_cost_attribution, current_cost_attribution
        async with self.sessions() as db:
            user = User(email=f'concurrent-{uuid.uuid4()}@example.com', hashed_password='!', role='admin')
            db.add(user)
            await db.flush()
            workspace = Workspace(name='concurrency test', owner_id=user.id)
            db.add(workspace)
            await db.flush()
            kb = KnowledgeBase(name='contract source', workspace_id=workspace.id)
            db.add(kb)
            await db.flush()
            dataset = EvalDataset(knowledge_base_id=kb.id, name='contracts', kind='agent_contract')
            db.add(dataset)
            await db.flush()
            version = await publish_dataset(db, dataset, None)
            runtime = await runtime_for(db, kb, user)
            await db.commit()
            user_id, workspace_id, version_id = user.id, workspace.id, version.id
        key = str(uuid.uuid4())
        async def submit():
            async with self.sessions() as db:
                actor = await db.get(User, user_id)
                task = await submit_task(db, actor, TaskInput(dataset_version_id=version_id, max_cost_usd=1), key)
                return task.id
        ids = await asyncio.gather(submit(), submit())
        self.assertEqual(ids[0], ids[1])
        async def execute(task_id):
            async with self.sessions() as db:
                expected = CostAttribution(user_id=user_id, workspace_id=workspace_id, logical_request_key=f'concurrent:{task_id}')
                context = set_cost_attribution(expected)
                async def checkpoint(result):
                    self.assertEqual(current_cost_attribution(), expected)
                try:
                    result = await run_agent_contracts(db, task_id=task_id, runtime_settings=runtime, on_case_completed=checkpoint)
                    self.assertTrue(all(case['status'] == 'passed' for case in result['cases']))
                finally:
                    reset_cost_attribution(context)
        first, second = uuid.uuid4(), uuid.uuid4()
        await asyncio.gather(execute(first), execute(second))
        async with self.sessions() as db:
            remaining = list(await db.scalars(select(Workspace).where(Workspace.id.in_([fixture_ids(first)[1], fixture_ids(second)[1]]))))
            self.assertEqual(remaining, [])

            from app.api.v1.evaluation_platform import import_ci_report
            from app.schemas.evaluation_platform import CIImportInput
            actor = await db.get(User, user_id)
            payload = CIImportInput(knowledge_base_id=kb.id, report={
                "status": "passed", "suite": {"name": "ci", "dataset_hash": "hash"},
                "run_id": str(uuid.uuid4()), "metrics": {"answer_correctness": None},
                "cases": [{"case_id": "ci-1", "kind": "rag", "status": "passed", "raw_secret": "ignored"}],
                "metric_observations": {"planned_cases": 1, "metrics": {"answer_correctness": {"scored": 0, "unscored": 1, "coverage": 0}}}})
            imported = await import_ci_report(payload, user=actor, db=db)
            duplicate = await import_ci_report(payload, user=actor, db=db)
            self.assertEqual(imported.id, duplicate.id)
            self.assertEqual(imported.kind, 'ci_report')
            self.assertEqual(imported.max_cost_usd, 0)
            self.assertIsNone(imported.eval_run_id)
            self.assertFalse(imported.summary['provenance']['source_verified'])
            self.assertNotIn('raw_secret', str(imported.results))
            self.assertEqual(imported.summary['scoring_coverage']['observations']['planned_cases'], 1)


    async def test_governance_pagination_links_and_event_rollback(self):
        from datetime import datetime, timedelta, timezone
        from sqlalchemy import select
        from unittest.mock import AsyncMock, patch
        from app.models.user import User
        from app.models.workspace import Workspace
        from app.models.knowledge_base import KnowledgeBase
        from app.models.document import Document, DocumentVersion
        from app.models.eval import EvalQuestion
        from app.models.ingest_job import IngestJob
        from app.models.evaluation_platform import EvalDataset, EvalDatasetVersion, RegressionPolicy, EvaluationEvent
        from app.services.data_platform_service import list_assets, list_data_jobs
        from app.worker import evaluation as worker
        async with self.sessions() as db:
            user = User(email=f"audit-{uuid.uuid4()}@example.invalid", hashed_password="!", role="admin")
            db.add(user)
            await db.flush()
            ws = Workspace(name="audit", owner_id=user.id)
            db.add(ws)
            await db.flush()
            kb = KnowledgeBase(name="audit", workspace_id=ws.id)
            db.add(kb)
            await db.flush()
            target = Document(knowledge_base_id=kb.id, filename="needs-review.md", updated_at=datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(days=1))
            healthy = [Document(knowledge_base_id=kb.id, filename=f"healthy-{i}.md") for i in range(101)]
            db.add_all([target, *healthy])
            await db.flush()
            candidate = DocumentVersion(document_id=target.id, file_path="/unused", review_status="pending")
            db.add(candidate)
            dataset = EvalDataset(knowledge_base_id=kb.id, name="frozen")
            db.add(dataset)
            await db.flush()
            anchors = [{"document_id": str(target.id), "quote": "gold"}] * 2
            version = EvalDatasetVersion(dataset_id=dataset.id, version_no=1, cases=[{"case_id": "one", "evidence_anchors": anchors}], dataset_hash="audit")
            db.add(version)
            db.add(EvalQuestion(knowledge_base_id=kb.id, question="legacy", evidence_anchors=anchors, expected_doc_id=target.id))
            await db.flush()
            stamp = datetime.now(timezone.utc).replace(tzinfo=None)
            jobs = [IngestJob(document_id=target.id, document_version_id=candidate.id, status="completed", created_at=stamp) for _ in range(3)]
            db.add_all(jobs)
            policy = RegressionPolicy(knowledge_base_id=kb.id, version_id=version.id, created_by_id=user.id, enabled=True, triggers=["deployment"], max_cost_usd=1)
            db.add(policy)
            await db.flush()
            events = [EvaluationEvent(knowledge_base_id=kb.id, event_type="deployment", identity=str(uuid.uuid4()), payload={}, created_at=stamp+timedelta(seconds=i)) for i in range(2)]
            db.add_all(events)
            await db.commit()
            scope = select(KnowledgeBase.id).where(KnowledgeBase.id == kb.id)
            rows = await list_assets(db, scope, limit=30, governance_only=True)
            self.assertEqual([row["id"] for row in rows], [target.id])
            self.assertEqual(rows[0]["eval_case_count"], 2)
            self.assertEqual(await list_assets(db, scope, limit=30, offset=30, governance_only=True), [])
            first = await list_data_jobs(db, scope, limit=2)
            second = await list_data_jobs(db, scope, limit=2, offset=2)
            self.assertEqual([row["id"] for row in first+second], sorted([j.id for j in jobs]))
            from fastapi import FastAPI
            from httpx import ASGITransport, AsyncClient
            from app.api.v1 import evaluation_platform as api
            app = FastAPI()
            app.include_router(api.router)
            app.dependency_overrides[api.get_current_user] = lambda: user
            app.dependency_overrides[api.get_db] = lambda: db
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/eval/policies", params={"knowledge_base_id": str(kb.id)})
            self.assertEqual(response.status_code, 200, response.text)
            row = response.json()[0]
            self.assertEqual(row["id"], str(policy.id))
            self.assertEqual(row["version_id"], str(version.id))
            self.assertEqual(row["dataset_name"], "frozen")
            self.assertEqual(row["dataset_kind"], "rag")
            self.assertEqual(row["dataset_version_no"], 1)
            self.assertEqual(row["owner_email"], user.email)
            self.assertIsNone(row["snapshot_name"])
            # A historical invalid binding must never expose another KB's name.
            from app.models.evaluation_platform import KnowledgeSnapshot
            other_kb = KnowledgeBase(name="private source", workspace_id=ws.id)
            db.add(other_kb)
            await db.flush()
            foreign_snapshot = KnowledgeSnapshot(knowledge_base_id=other_kb.id, created_by_id=user.id,
                name="private snapshot name", business_date=stamp.date(), manifest={}, content_hash="test")
            db.add(foreign_snapshot)
            await db.flush()
            policy.snapshot_id = foreign_snapshot.id
            await db.commit()
            payload = {"knowledge_base_id": str(kb.id), "version_id": str(version.id),
                       "snapshot_id": str(foreign_snapshot.id), "max_cost_usd": 1}
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                hidden = await client.get("/eval/policies", params={"knowledge_base_id": str(kb.id)})
                self.assertEqual(hidden.status_code, 200)
                self.assertIsNone(hidden.json()[0]["snapshot_name"])
                self.assertNotIn("private snapshot name", hidden.text)
                for method, path in ((client.post, "/eval/policies"), (client.put, f"/eval/policies/{policy.id}")):
                    rejected = await method(path, json=payload)
                    self.assertEqual(rejected.status_code, 422, rejected.text)
                    self.assertEqual(rejected.json()["detail"], "snapshot_scope_mismatch")
                version.snapshot_id = foreign_snapshot.id
                await db.commit()
                payload["snapshot_id"] = None
                default_rejected = await client.post("/eval/policies", json=payload)
                self.assertEqual(default_rejected.status_code, 422, default_rejected.text)
                self.assertEqual(default_rejected.json()["detail"], "snapshot_scope_mismatch")
            # Restore valid fixture inputs for the independent dispatch test below.
            policy.snapshot_id = None
            version.snapshot_id = None
            await db.commit()
            event_ids = [event.id for event in events]
        async def submit(db, user, payload, key):
            if key.endswith(f":event:{event_ids[0]}"):
                raise RuntimeError("synthetic dispatch failure")
        dispatch = AsyncMock(side_effect=submit)
        with patch.object(worker, "SessionLocal", self.sessions), patch.object(worker, "submit_task", dispatch):
            await worker.process_events()
        async with self.sessions() as db:
            rows = list(await db.scalars(select(EvaluationEvent).where(EvaluationEvent.id.in_(event_ids)).order_by(EvaluationEvent.created_at)))
            self.assertTrue(all(row.processed_at for row in rows))
            self.assertTrue(rows[0].payload["dispatch_errors"])
            self.assertEqual(rows[1].payload["dispatch_errors"], {})
            self.assertEqual(sum(call.args[3].endswith(f":event:{event_id}") for call in dispatch.await_args_list for event_id in event_ids), 2)
