"""Run against a disposable, migrated TEST_PLATFORM_DATABASE_URL."""

import asyncio
import os
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.ingest_jobs import cancel_job, retry_job
from app.config import settings
from app.models.document import Document, DocumentVersion
from app.models.ingest_job import IngestJob
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.models.workspace import Workspace
from app.services import document_service
from app.worker import tasks

OLD = datetime(2000, 1, 1, tzinfo=timezone.utc)
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def lane(tmp_path, monkeypatch):
    url = os.environ.get("TEST_PLATFORM_DATABASE_URL", "")
    if "test" not in url.rsplit("/", 1)[-1].split("?")[0]:
        pytest.skip("disposable PostgreSQL required")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(tasks, "SessionLocal", sessions)
    monkeypatch.setattr("app.db.SessionLocal", sessions)
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    # Only age explicitly backdated rows in this disposable test database.
    monkeypatch.setattr(settings, "worker_stale_job_seconds", 365 * 86400)
    enqueue = {name: AsyncMock() for name in ("ingest", "reindex", "reparse", "extract_graph")}
    for name, mock in enqueue.items():
        monkeypatch.setattr(tasks, f"enqueue_{name}", mock)
    monkeypatch.setattr(document_service, "enqueue_ingest", AsyncMock())
    try:
        async with sessions() as db:
            user = User(email=f"{uuid.uuid4()}@example.invalid", hashed_password="!", role="admin")
            db.add(user)
            await db.flush()
            workspace = Workspace(name="dispatch", owner_id=user.id)
            db.add(workspace)
            await db.flush()
            kb = KnowledgeBase(name="dispatch", workspace_id=workspace.id)
            db.add(kb)
            await db.commit()
            kb_id = kb.id
            try:
                yield SimpleNamespace(db=db, sessions=sessions, user=user, kb=kb, enqueue=enqueue)
            finally:
                await db.rollback()
                await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == kb_id))
                await db.commit()
    finally:
        await engine.dispose()


async def _upload(lane, data=b"first"):
    return await document_service.create_document_with_upload(
        lane.db, lane.kb.id, "guide.md", "text/markdown", data, actor_id=lane.user.id
    )


async def _job(lane, status="pending"):
    rows = await lane.db.scalars(
        select(IngestJob)
        .join(Document, IngestJob.document_id == Document.id)
        .where(Document.knowledge_base_id == lane.kb.id, IngestJob.status == status)
    )
    return rows.one()


async def _retry_source(lane, kind):
    doc = await _upload(lane)
    source = await _job(lane)
    source.status, source.failure_kind, source.type = "failed", "exhausted", kind
    doc.status = "failed"
    await lane.db.commit()
    return source, doc


@pytest.mark.parametrize("retry_kind", [None, "ingest", "reindex", "reparse"])
async def test_commit_before_dispatch_replays_one_normal_delivery(lane, monkeypatch, retry_kind):
    kind = retry_kind or "ingest"
    if retry_kind:
        source, _ = await _retry_source(lane, kind)

    # Process exits after the transaction commits but before the Redis call.
    lost = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(document_service, f"enqueue_{kind}", lost)
    with pytest.raises(asyncio.CancelledError):
        if retry_kind:
            await retry_job(source.id, lane.user, lane.db)
        else:
            await _upload(lane)
    job = await _job(lane)
    if retry_kind:
        assert (await retry_job(source.id, lane.user, lane.db)).id == job.id
        assert job.retry_of_id == source.id
    lost.assert_awaited_once_with(str(job.id))
    assert job.attempts == 0 and job.started_at is None
    assert (await tasks.recover_stale_jobs({}))["recovered"] == 0
    job.created_at = OLD.replace(tzinfo=None)
    await lane.db.commit()

    # A transient failure or another crash halfway through recovery must
    # leave this same delivery eligible, without consuming attempt one.
    enqueue = lane.enqueue[kind]
    enqueue.side_effect = [ConnectionError("queue unavailable"), None]
    assert (await tasks.recover_stale_jobs({}))["recovered"] == 0
    await lane.db.refresh(job)
    assert job.status == "pending" and job.started_at is not None and job.attempts == 0
    assert (await tasks.recover_stale_jobs({}))["recovered"] == 0
    enqueue.assert_awaited_once_with(str(job.id))
    enqueue.reset_mock()
    job.started_at = OLD
    await lane.db.commit()
    results = await asyncio.gather(tasks.recover_stale_jobs({}), tasks.recover_stale_jobs({}))
    assert sum(item["recovered"] for item in results) == 1
    enqueue.assert_awaited_once_with(str(job.id))
    await lane.db.refresh(job)
    assert job.status == "pending" and job.attempts == 0
    assert tasks._claim_job_attempt(job, {"job_try": 1}) is None
    assert job.attempts == 1


async def test_initial_lease_rotates_backlog_and_respects_scanning(lane, monkeypatch):
    doc = await _upload(lane)
    original = await _job(lane)
    upload = await lane.db.get(DocumentVersion, original.document_version_id)
    scanner = AsyncMock(side_effect=tasks.AntivirusUnavailable)
    monkeypatch.setattr(tasks, "scan_with_clamav", scanner)
    original.created_at = OLD.replace(tzinfo=None)
    clean = {str(original.id)}
    for number in range(2, 23):
        version = DocumentVersion(
            document_id=doc.id,
            version_no=number,
            file_path=upload.file_path,
            scan_status="clean" if number <= 21 else "pending",
        )
        lane.db.add(version)
        await lane.db.flush()
        job = IngestJob(
            id=uuid.uuid4(),
            document_id=doc.id,
            document_version_id=version.id,
            created_at=OLD.replace(tzinfo=None),
        )
        lane.db.add(job)
        if version.scan_status == "clean":
            clean.add(str(job.id))
    await lane.db.commit()
    assert (await tasks.scan_pending_uploads({}))["queued"] == 20
    scanner.assert_awaited_once()
    assert (await tasks.recover_stale_jobs({}))["recovered"] == 1
    assert {c.args[0] for c in lane.enqueue["ingest"].await_args_list} == clean


async def test_lost_enqueue_ack_cannot_fail_an_already_claimed_upload(lane, monkeypatch):
    async def accepted_then_disconnected(job_id):
        async with lane.sessions() as db:
            job = await db.get(IngestJob, uuid.UUID(job_id), with_for_update=True)
            doc = await db.get(Document, job.document_id)
            job.status, job.attempts, doc.status = "running", 1, "parsing"
            await db.commit()
        raise ConnectionError("lost acknowledgement")

    monkeypatch.setattr(document_service, "enqueue_ingest", accepted_then_disconnected)
    doc = await _upload(lane)
    job = await _job(lane, "running")
    await lane.db.refresh(doc)
    assert job.attempts == 1 and job.failure_kind is None and doc.status == "parsing"


async def test_late_delivery_cannot_revive_durable_enqueue_failure(lane, monkeypatch):
    monkeypatch.setattr(document_service, "enqueue_ingest", AsyncMock(side_effect=ConnectionError))
    with pytest.raises(ConnectionError):
        await _upload(lane)
    job = await _job(lane, "failed")
    assert job.manual_retry_allowed
    assert (await tasks.ingest_document({}, str(job.id)))["status"] == "skipped"
    await lane.db.refresh(job)
    assert job.status == "failed" and job.attempts == 0


@pytest.mark.parametrize("state", ["upload", "retry", "published", "sibling"])
async def test_queued_cancel_is_atomic_even_if_the_worker_never_runs(lane, state):
    if state == "retry":
        source, doc = await _retry_source(lane, "ingest")
        job = await retry_job(source.id, lane.user, lane.db)
    else:
        doc = await _upload(lane)
        job = await _job(lane)
    if state == "published":
        first = await lane.db.get(DocumentVersion, job.document_version_id)
        first.is_current, first.publish_status = True, "published"
        doc.current_version_id, doc.status, job.status = first.id, "indexed", "completed"
        await lane.db.commit()
        await _upload(lane, b"second")
        job = await _job(lane)
    elif state == "sibling":
        await _upload(lane, b"second")
    cancelled = await cancel_job(job.id, lane.user, lane.db)
    assert cancelled.status == "cancelled" and cancelled.finished_at is not None
    await lane.db.refresh(doc)
    assert doc.status == {"published": "indexed", "sibling": "pending"}.get(state, "failed")
    if state == "published":
        assert doc.current_version_id == first.id
    if state == "sibling":
        sibling = await _job(lane)
        await cancel_job(sibling.id, lane.user, lane.db)
        await lane.db.refresh(doc)
        assert doc.status == "failed"
    assert (await tasks.ingest_document({}, str(job.id)))["status"] == "cancelled"


async def test_two_publishers_serialize_on_parent_before_locking_versions(lane):
    doc = await _upload(lane)
    await _upload(lane, b"second")
    versions = list(
        await lane.db.scalars(
            select(DocumentVersion)
            .where(DocumentVersion.document_id == doc.id)
            .order_by(DocumentVersion.version_no)
        )
    )
    for version in versions:
        version.index_status, version.publish_status = "indexed", "pending"
    await lane.db.commit()

    # Hold the common parent until both requests have read their own candidate.
    # A version-first implementation now holds both siblings and deadlocks.
    waiting = [asyncio.Event(), asyncio.Event()]

    async def publish(index):
        async with lane.sessions() as db:
            version = await db.get(DocumentVersion, versions[index].id)
            await db.get(Document, doc.id)
            waiting[index].set()
            try:
                result = await document_service.publish_document_version(
                    db,
                    version,
                    decision="publish",
                    reason="ready",
                    idempotency_key=str(uuid.uuid4()),
                    actor_id=lane.user.id,
                )
                return result.publish_status
            except document_service.InvalidDocumentPublish as exc:
                return str(exc)

    async with asyncio.timeout(10):
        await lane.db.get(Document, doc.id, with_for_update=True)
        publishers = [asyncio.create_task(publish(i)) for i in range(2)]
        await asyncio.gather(*(event.wait() for event in waiting))
        await lane.db.commit()
        older, newer = await asyncio.gather(*publishers)
    assert older in {"published", "publish_decision_immutable"}
    assert newer == "published"
    await lane.db.refresh(doc)
    assert doc.status == "indexed" and doc.current_version_id == versions[1].id
    current = await lane.db.scalars(
        select(DocumentVersion.id).where(
            DocumentVersion.document_id == doc.id, DocumentVersion.is_current.is_(True)
        )
    )
    assert current.one() == versions[1].id
