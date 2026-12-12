"""I-06: technical indexing is separated from business publication.

Covers the worker gate, the owner publish decision, candidate isolation in
retrieval and the owner-only trial retrieval against an unpublished version.
"""
import unittest
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.dialects import postgresql

from app.api.v1.documents import (
    document_review_queue,
    parse_preview,
    publish_document_version as publish_endpoint,
    trial_retrieval,
)
from app.api.v1.knowledge_bases import update_kb
from app.models.audit import AuditLog
from app.models.document import Document, DocumentVersion
from app.models.ingest_job import IngestJob
from app.models.knowledge_base import KnowledgeBase
from app.retrieval.keyword_search import _build_stmt
from app.retrieval.vector_search import Candidate, served_version_condition
from app.schemas.document import DocumentPublishRequest, TrialRetrievalRequest
from app.schemas.knowledge_base import KnowledgeBaseUpdate
from app.services.document_service import (
    InvalidDocumentPublish,
    publish_document_version,
)
from app.worker.tasks import ingest_document


class WorkerSession:
    def __init__(self, document, versions, jobs, knowledge_base=None):
        self.document = document
        self.versions = {version.id: version for version in versions}
        self.jobs = {job.id: job for job in jobs}
        self.knowledge_base = knowledge_base
        self.commits = 0
        self.executed = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, model, object_id, **kwargs):
        if model is IngestJob:
            return self.jobs.get(object_id)
        if model is Document and object_id == self.document.id:
            return self.document
        if model is DocumentVersion:
            return self.versions.get(object_id)
        if model is KnowledgeBase:
            return self.knowledge_base
        return None

    async def scalars(self, statement):
        return list(self.versions.values())

    async def execute(self, statement):
        self.executed.append(statement)
        for version in self.versions.values():
            version.is_current = False

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        return None

    async def flush(self):
        return None


def _job(document_id, version_id):
    return IngestJob(
        id=uuid.uuid4(),
        document_id=document_id,
        document_version_id=version_id,
        type="ingest",
        status="pending",
        progress=0,
        attempts=0,
    )


class WorkerPublishGateTest(unittest.IsolatedAsyncioTestCase):
    async def _run(self, policy: str, *, current_version=None):
        document_id = uuid.uuid4()
        versions = []
        if current_version is not None:
            versions.append(current_version)
        target = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=2, is_current=False
        )
        versions.append(target)
        document = Document(
            id=document_id,
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
            current_version_id=current_version.id if current_version else None,
            status="indexed" if current_version else "parsing",
        )
        job = _job(document_id, target.id)
        kb = KnowledgeBase(
            id=document.knowledge_base_id,
            workspace_id=uuid.uuid4(),
            name="制度库",
            publish_policy=policy,
        )
        session = WorkerSession(document, versions, [job], knowledge_base=kb)
        self.session = session
        graph = AsyncMock()
        with (
            patch("app.worker.tasks.SessionLocal", return_value=session),
            patch("app.worker.tasks.run_ingestion", new=AsyncMock(return_value=3)),
            patch(
                "app.worker.tasks.get_effective_settings",
                new=AsyncMock(return_value={"graph_auto_build": True}),
            ),
            patch("app.worker.tasks.create_and_enqueue_graph_job", new=graph),
        ):
            result = await ingest_document({}, str(job.id))
        return document, target, job, result, graph

    async def test_auto_policy_promotes_and_records_publication(self):
        document, target, job, result, graph = await self._run("auto")

        self.assertEqual("completed", job.status)
        self.assertTrue(target.is_current)
        self.assertEqual(target.id, document.current_version_id)
        self.assertEqual("published", target.publish_status)
        self.assertIsNotNone(target.published_at)
        self.assertEqual("indexed", document.status)
        self.assertEqual("published", result["publish_status"])
        graph.assert_awaited_once()

    async def test_review_policy_indexes_without_promoting(self):
        document, target, job, result, graph = await self._run("review")

        self.assertEqual("completed", job.status)
        self.assertFalse(target.is_current)
        self.assertIsNone(document.current_version_id)
        self.assertEqual("pending", target.publish_status)
        self.assertIsNone(target.published_at)
        # An indexed version awaiting acceptance is an owner decision, not a failure.
        self.assertEqual("review_required", document.status)
        self.assertEqual("pending", result["publish_status"])
        graph.assert_not_awaited()

    async def test_unapplied_corrections_force_acceptance_even_under_auto_policy(self):
        document_id = uuid.uuid4()
        target = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=2, is_current=False,
            parse_metadata={"corrections": {"applied": 1, "unapplied": 2}},
        )
        document = Document(
            id=document_id, knowledge_base_id=uuid.uuid4(), filename="policy.md",
            current_version_id=None, status="parsing",
        )
        job = _job(document_id, target.id)
        kb = KnowledgeBase(id=document.knowledge_base_id, workspace_id=uuid.uuid4(), name="制度库", publish_policy="auto")
        session = WorkerSession(document, [target], [job], knowledge_base=kb)
        with (
            patch("app.worker.tasks.SessionLocal", return_value=session),
            patch("app.worker.tasks.run_ingestion", new=AsyncMock(return_value=3)),
            patch("app.worker.tasks.get_effective_settings", new=AsyncMock(return_value={"graph_auto_build": False})),
        ):
            result = await ingest_document({}, str(job.id))

        # A corrected version whose fixes no longer match the parse must be
        # accepted by an owner, whatever the knowledge base policy says.
        self.assertEqual("pending", target.publish_status)
        self.assertFalse(target.is_current)
        self.assertIsNone(document.current_version_id)
        self.assertEqual("review_required", document.status)
        self.assertEqual("pending", result["publish_status"])

    async def test_review_policy_keeps_previous_version_serving_users(self):
        previous = DocumentVersion(
            id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=1, is_current=True,
            publish_status="published",
        )
        document, target, job, result, graph = await self._run("review", current_version=previous)

        self.assertTrue(previous.is_current)
        self.assertEqual(previous.id, document.current_version_id)
        self.assertEqual("pending", target.publish_status)
        self.assertEqual("indexed", document.status)
        graph.assert_not_awaited()

    async def test_auto_promotion_retires_older_pending_versions(self):
        # A knowledge base switched from review back to auto may still hold
        # candidates nobody accepted; the next automatic promotion closes them.
        document, target, job, result, graph = await self._run("auto")
        session_statements = [
            str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
            for statement in self.session.executed
        ]
        supersede = [sql for sql in session_statements if "publish_status='superseded'" in sql]
        self.assertEqual(1, len(supersede), session_statements)
        self.assertIn(f"document_versions.version_no < {target.version_no}", supersede[0])
        self.assertIn(f"document_versions.id != '{target.id}'", supersede[0])
        self.assertTrue(target.is_current)
        self.assertEqual("published", target.publish_status)


class _PublishSession:
    def __init__(self, version: DocumentVersion, document: Document, current: DocumentVersion | None = None):
        self.version = version
        self.document = document
        self.current = current
        self.added = []
        self.commits = 0
        self.demoted = False
        self.executed = []

    async def get(self, model, object_id, **kwargs):
        if model is DocumentVersion and object_id == self.version.id:
            return self.version
        if model is DocumentVersion and self.current is not None and object_id == self.current.id:
            return self.current
        if model is Document and object_id == self.document.id:
            return self.document
        return None

    async def execute(self, statement):
        self.executed.append(statement)
        self.demoted = True
        if self.current is not None:
            self.current.is_current = False

    async def flush(self):
        return None

    async def scalars(self, _statement):
        # No feedback case links this document.
        return []

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        return None


def _pending_version(document_id, version_no=2):
    return DocumentVersion(
        id=uuid.uuid4(),
        document_id=document_id,
        version_no=version_no,
        file_path="/tmp/policy.md",
        index_status="indexed",
        publish_status="pending",
        quality_status="passed",
        redaction_status="not_needed",
        scan_status="clean",
    )


class PublishDecisionTest(unittest.IsolatedAsyncioTestCase):
    async def test_publish_promotes_atomically_and_is_idempotent(self):
        document_id = uuid.uuid4()
        current = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=1, is_current=True,
            publish_status="published",
        )
        pending = _pending_version(document_id)
        document = Document(
            id=document_id, knowledge_base_id=uuid.uuid4(), filename="policy.md",
            current_version_id=current.id, status="indexed",
        )
        db = _PublishSession(pending, document, current)
        actor = uuid.uuid4()

        published = await publish_document_version(
            db, pending, decision="publish", reason="样例问题全部命中", idempotency_key="pub-1", actor_id=actor
        )

        self.assertEqual("published", published.publish_status)
        self.assertTrue(pending.is_current)
        self.assertFalse(current.is_current)
        self.assertTrue(db.demoted)
        self.assertEqual(pending.id, document.current_version_id)
        self.assertEqual("indexed", document.status)
        self.assertEqual(actor, pending.published_by_id)
        self.assertIsNotNone(pending.published_at)
        audit = [item for item in db.added if isinstance(item, AuditLog)]
        self.assertEqual(["document.published"], [item.action for item in audit])
        self.assertEqual(1, db.commits)

        again = await publish_document_version(
            db, pending, decision="reject", reason="重复提交", idempotency_key="pub-1", actor_id=actor
        )
        self.assertEqual("published", again.publish_status)
        self.assertEqual(1, db.commits)

        with self.assertRaisesRegex(InvalidDocumentPublish, "publish_decision_immutable"):
            await publish_document_version(
                db, pending, decision="reject", reason="改变主意", idempotency_key="pub-2", actor_id=actor
            )

    async def test_publish_reads_locked_rows_fresh_instead_of_the_identity_map(self):
        from sqlalchemy.ext.asyncio import AsyncSession

        document_id = uuid.uuid4()
        current = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=3, is_current=True,
            publish_status="published",
        )
        stale_pending = _pending_version(document_id, version_no=2)
        document = Document(
            id=document_id, knowledge_base_id=uuid.uuid4(), filename="policy.md",
            current_version_id=current.id, status="indexed",
        )
        calls: list[tuple[str, dict]] = []

        class RefreshingSession(_PublishSession, AsyncSession):
            def __init__(self):
                _PublishSession.__init__(self, stale_pending, document, current)

            async def get(self, model, object_id, **kwargs):
                calls.append((model.__name__, kwargs))
                return await _PublishSession.get(self, model, object_id, **kwargs)

        db = RefreshingSession()
        result = await publish_document_version(
            db, stale_pending, decision="publish", reason="并发验收", idempotency_key="k", actor_id=uuid.uuid4()
        )

        # Every row read under the lock re-populates the ORM object so a
        # concurrent publish/promotion cannot be overridden by a stale snapshot.
        self.assertEqual("superseded", result.publish_status)
        locked_reads = [kwargs for _, kwargs in calls if kwargs.get("with_for_update")]
        self.assertEqual(
            ["Document", "DocumentVersion"],
            [name for name, kwargs in calls if kwargs.get("with_for_update")],
        )
        self.assertTrue(all(kwargs.get("populate_existing") for kwargs in locked_reads))
        self.assertTrue(all(kwargs.get("populate_existing") for name, kwargs in calls if name == "DocumentVersion"))

    async def test_reject_keeps_previous_version_and_never_promotes(self):
        document_id = uuid.uuid4()
        current = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=1, is_current=True,
            publish_status="published",
        )
        pending = _pending_version(document_id)
        document = Document(
            id=document_id, knowledge_base_id=uuid.uuid4(), filename="policy.md",
            current_version_id=current.id, status="indexed",
        )
        db = _PublishSession(pending, document, current)

        rejected = await publish_document_version(
            db, pending, decision="reject", reason="表格列错位", idempotency_key="rej-1", actor_id=uuid.uuid4()
        )

        self.assertEqual("rejected", rejected.publish_status)
        self.assertFalse(pending.is_current)
        self.assertTrue(current.is_current)
        self.assertFalse(db.demoted)
        self.assertEqual(current.id, document.current_version_id)
        self.assertEqual("indexed", pending.index_status)

    async def test_reject_without_current_version_marks_document_rejected(self):
        document_id = uuid.uuid4()
        pending = _pending_version(document_id, version_no=1)
        document = Document(
            id=document_id, knowledge_base_id=uuid.uuid4(), filename="policy.md",
            current_version_id=None, status="review_required",
        )
        db = _PublishSession(pending, document)

        await publish_document_version(
            db, pending, decision="reject", reason="内容不完整", idempotency_key="rej-2", actor_id=uuid.uuid4()
        )

        self.assertEqual("rejected", document.status)
        self.assertIsNone(document.current_version_id)

    async def test_older_pending_version_is_superseded_by_newer_current(self):
        document_id = uuid.uuid4()
        current = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=3, is_current=True,
            publish_status="published",
        )
        pending = _pending_version(document_id, version_no=2)
        document = Document(
            id=document_id, knowledge_base_id=uuid.uuid4(), filename="policy.md",
            current_version_id=current.id, status="indexed",
        )
        db = _PublishSession(pending, document, current)

        result = await publish_document_version(
            db, pending, decision="publish", reason="晚到的验收", idempotency_key="pub-old", actor_id=uuid.uuid4()
        )

        self.assertEqual("superseded", result.publish_status)
        self.assertFalse(pending.is_current)
        self.assertTrue(current.is_current)
        self.assertFalse(db.demoted)
        self.assertEqual(current.id, document.current_version_id)

    async def test_publish_closes_acceptance_on_older_pending_versions(self):
        # Observed on the real stack: after v2 was published, the still-pending
        # v1 stayed in the review queue although it could only ever end up
        # superseded. Promotion must retire it in the same transaction, while
        # newer pending versions remain an open decision.
        document_id = uuid.uuid4()
        pending = _pending_version(document_id, version_no=2)
        document = Document(
            id=document_id, knowledge_base_id=uuid.uuid4(), filename="policy.md",
            current_version_id=None, status="review_required",
        )
        db = _PublishSession(pending, document)

        await publish_document_version(
            db, pending, decision="publish", reason="验收通过", idempotency_key="pub-2", actor_id=uuid.uuid4()
        )

        compiled = [
            str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
            for statement in db.executed
        ]
        supersede = [sql for sql in compiled if "publish_status='superseded'" in sql]
        self.assertEqual(1, len(supersede), compiled)
        self.assertIn("document_versions.version_no < 2", supersede[0])
        self.assertIn("document_versions.publish_status = 'pending'", supersede[0])
        self.assertIn(f"document_versions.id != '{pending.id}'", supersede[0])
        # The demotion statement and the supersede statement both precede the
        # commit: retiring stale candidates is part of the promotion itself.
        self.assertEqual(2, len(compiled))
        self.assertEqual(1, db.commits)

    async def test_only_indexed_pending_versions_are_publishable(self):
        document_id = uuid.uuid4()
        document = Document(
            id=document_id, knowledge_base_id=uuid.uuid4(), filename="policy.md",
        )
        candidate = _pending_version(document_id)
        candidate.index_status = "candidate"
        with self.assertRaisesRegex(InvalidDocumentPublish, "version_not_publishable"):
            await publish_document_version(
                _PublishSession(candidate, document), candidate, decision="publish",
                reason="未索引", idempotency_key="k", actor_id=uuid.uuid4(),
            )
        auto = _pending_version(document_id)
        auto.publish_status = "not_required"
        with self.assertRaisesRegex(InvalidDocumentPublish, "publish_decision_immutable"):
            await publish_document_version(
                _PublishSession(auto, document), auto, decision="publish",
                reason="自动发布版本", idempotency_key="k", actor_id=uuid.uuid4(),
            )
        with self.assertRaisesRegex(InvalidDocumentPublish, "invalid_publish"):
            await publish_document_version(
                _PublishSession(_pending_version(document_id), document),
                _pending_version(document_id), decision="publish", reason="   ",
                idempotency_key="k", actor_id=uuid.uuid4(),
            )


class PublishEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_publish_requires_owner_and_maps_conflicts(self):
        document_id = uuid.uuid4()
        version = _pending_version(document_id)
        version.publish_status = "rejected"
        document = Document(id=document_id, knowledge_base_id=uuid.uuid4(), filename="a.md")
        db = AsyncMock()
        db.get = AsyncMock(side_effect=[version, document, document])
        permission = AsyncMock()

        with (
            patch("app.api.v1.documents.require_kb_permission", new=permission),
            self.assertRaises(HTTPException) as raised,
        ):
            await publish_endpoint(
                version.id,
                DocumentPublishRequest(decision="publish", reason="ok"),
                idempotency_key="key-1",
                user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                db=db,
            )

        self.assertEqual(("owner",), permission.await_args.kwargs["levels"])
        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual("publish_decision_immutable", raised.exception.detail["code"])

    async def test_review_queue_lists_publish_pending_versions(self):
        db = AsyncMock()
        db.scalars = AsyncMock(return_value=[])
        with patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()):
            await document_review_queue(uuid.uuid4(), user=SimpleNamespace(id=uuid.uuid4()), db=db)
        statement = str(db.scalars.await_args.args[0].compile(dialect=postgresql.dialect()))
        self.assertIn("document_versions.review_status = ", statement)
        self.assertIn("document_versions.publish_status = ", statement)
        self.assertIn(" OR ", statement)


class CandidateIsolationTest(unittest.TestCase):
    def test_ordinary_retrieval_only_sees_current_versions(self):
        condition = str(served_version_condition().compile(dialect=postgresql.dialect()))
        self.assertTrue(
            condition.startswith("chunks.document_version_id = documents.current_version_id AND ")
        )
        # I-07: the current version is only served while its document applies.
        self.assertIn("documents.effective_from IS NULL OR documents.effective_from <=", condition)
        self.assertIn("NOT (EXISTS (SELECT", condition)

    def test_trial_version_replaces_its_documents_current_version(self):
        version_id = uuid.uuid4()
        statement = _build_stmt(func.to_tsquery("simple", "报销"), [uuid.uuid4()], 5, [version_id])
        sql = str(statement.compile(dialect=postgresql.dialect()))
        self.assertIn("chunks.fts_vector IS NOT NULL", sql)
        self.assertIn(
            "chunks.document_version_id = documents.current_version_id AND ",
            sql,
        )
        self.assertIn("AND (documents.id NOT IN (SELECT document_versions.document_id", sql)
        self.assertIn("chunks.document_version_id IN (", sql)
        self.assertIn("chunks.knowledge_base_id IN (", sql)


class TrialRetrievalEndpointTest(unittest.IsolatedAsyncioTestCase):
    def _fixture(self, publish_status="pending", index_status="indexed"):
        document_id = uuid.uuid4()
        version = _pending_version(document_id)
        version.publish_status = publish_status
        version.index_status = index_status
        document = Document(
            id=document_id, knowledge_base_id=uuid.uuid4(), filename="a.md",
            current_version_id=uuid.uuid4(),
        )
        db = AsyncMock()
        db.get = AsyncMock(side_effect=[version, document])
        db.add = lambda item: None
        return version, document, db

    async def test_trial_retrieval_targets_the_preview_version_and_flags_hits(self):
        version, document, db = self._fixture()
        hit = Candidate(
            chunk_id=uuid.uuid4(), document_id=document.id, document_version_id=version.id,
            knowledge_base_id=document.knowledge_base_id, seq=1, content="报销上限 2000 元",
            heading_path="报销", page_from=1, page_to=1, score=0.9,
        )
        other = Candidate(
            chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), document_version_id=uuid.uuid4(),
            knowledge_base_id=document.knowledge_base_id, seq=2, content="其他文档", heading_path="",
            page_from=0, page_to=0, score=0.5,
        )
        permission = AsyncMock()
        ai_consume = AsyncMock()
        retrieve = AsyncMock(return_value=[hit, other])
        with (
            patch("app.api.v1.documents.require_kb_permission", new=permission),
            patch("app.api.v1.documents.require_kb_ai_consume", new=ai_consume),
            patch("app.api.v1.documents._ensure_can_start_job", new=AsyncMock()),
            patch("app.api.v1.documents.retrieve", new=retrieve),
        ):
            result = await trial_retrieval(
                version.id,
                TrialRetrievalRequest(query="报销上限", top_k=5),
                user=SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False),
                db=db,
            )

        self.assertEqual(("owner",), permission.await_args.kwargs["levels"])
        # Trial retrieval spends embedding budget: the AI-consume capability is
        # required just like retrieval debug.
        self.assertEqual(document.knowledge_base_id, ai_consume.await_args.args[0])
        self.assertEqual([version.id], retrieve.await_args.kwargs["preview_version_ids"])
        self.assertEqual([document.knowledge_base_id], retrieve.await_args.args[2])
        self.assertEqual(1, result.preview_hits)
        self.assertEqual([True, False], [item.from_preview_version for item in result.candidates])

    async def test_trial_retrieval_rejects_versions_that_are_not_awaiting_acceptance(self):
        for publish_status, index_status in (("published", "indexed"), ("pending", "candidate")):
            version, _, db = self._fixture(publish_status, index_status)
            with (
                patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
                patch("app.api.v1.documents.require_kb_ai_consume", new=AsyncMock()),
                patch("app.api.v1.documents.retrieve", new=AsyncMock()) as retrieve,
                self.assertRaises(HTTPException) as raised,
            ):
                await trial_retrieval(
                    version.id,
                    TrialRetrievalRequest(query="报销上限"),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False),
                    db=db,
                )
            self.assertEqual("version_not_trialable", raised.exception.detail["code"])
            retrieve.assert_not_awaited()

    async def test_owner_without_ai_consume_cannot_trial(self):
        version, _, db = self._fixture()
        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            patch(
                "app.api.v1.documents.require_kb_ai_consume",
                new=AsyncMock(side_effect=HTTPException(status_code=403, detail="ai_consume_required")),
            ),
            patch("app.api.v1.documents.retrieve", new=AsyncMock()) as retrieve,
            self.assertRaises(HTTPException) as raised,
        ):
            await trial_retrieval(
                version.id,
                TrialRetrievalRequest(query="报销上限"),
                user=SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False),
                db=db,
            )
        self.assertEqual(403, raised.exception.status_code)
        retrieve.assert_not_awaited()

    async def test_demo_sessions_cannot_trial_unpublished_versions(self):
        version, _, db = self._fixture()
        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            self.assertRaises(HTTPException) as raised,
        ):
            await trial_retrieval(
                version.id,
                TrialRetrievalRequest(query="报销上限"),
                user=SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=True),
                db=db,
            )
        self.assertEqual(403, raised.exception.status_code)


class PreviewVisibilityTest(unittest.IsolatedAsyncioTestCase):
    async def test_publish_pending_version_is_previewable_by_readers(self):
        now = datetime.now(timezone.utc)
        document_id = uuid.uuid4()
        version = _pending_version(document_id)
        document = Document(
            id=document_id, knowledge_base_id=uuid.uuid4(), filename="a.md",
            current_version_id=uuid.uuid4(), created_at=now, updated_at=now,
        )
        db = AsyncMock()
        db.get = AsyncMock(side_effect=[document, version])
        db.scalars = AsyncMock(side_effect=[[], []])
        permission = AsyncMock()
        with patch("app.api.v1.documents.require_kb_permission", new=permission):
            result = await parse_preview(
                document_id, version_id=version.id,
                user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
            )
        # Only the ordinary read check ran; no owner escalation for a redacted,
        # indexed version awaiting acceptance.
        self.assertEqual(1, permission.await_count)
        self.assertNotIn("levels", permission.await_args.kwargs)
        self.assertEqual("pending", result.publish_status)


class PublishPolicySettingTest(unittest.IsolatedAsyncioTestCase):
    async def test_publish_policy_change_requires_owner_and_is_audited(self):
        kb = KnowledgeBase(id=uuid.uuid4(), workspace_id=uuid.uuid4(), name="制度库")
        db = AsyncMock()
        db.get = AsyncMock(return_value=kb)
        db.add = lambda item: None
        permission = AsyncMock()
        audit = AsyncMock()
        with (
            patch("app.api.v1.knowledge_bases.require_kb_permission", new=permission),
            patch("app.api.v1.knowledge_bases.record_audit_log", new=audit),
            patch("app.api.v1.knowledge_bases._get_knowledge_base_out", new=AsyncMock(return_value=SimpleNamespace())),
        ):
            await update_kb(
                kb.id, KnowledgeBaseUpdate(publish_policy="review"),
                user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
            )
        self.assertEqual("review", kb.publish_policy)
        self.assertEqual(("owner",), permission.await_args_list[-1].kwargs["levels"])
        self.assertEqual("knowledge_base.publish_policy", audit.await_args.kwargs["action"])

    def test_publish_policy_only_accepts_known_values(self):
        with self.assertRaises(ValueError):
            KnowledgeBaseUpdate(publish_policy="manual")

    async def test_explicit_null_publish_policy_is_rejected_before_the_column(self):
        kb = KnowledgeBase(id=uuid.uuid4(), workspace_id=uuid.uuid4(), name="制度库", publish_policy="review")
        db = AsyncMock()
        db.get = AsyncMock(return_value=kb)
        with (
            patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()),
            self.assertRaises(HTTPException) as raised,
        ):
            await update_kb(
                kb.id, KnowledgeBaseUpdate(publish_policy=None),
                user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
            )
        self.assertEqual(400, raised.exception.status_code)
        self.assertEqual("review", kb.publish_policy)


if __name__ == "__main__":
    unittest.main()
