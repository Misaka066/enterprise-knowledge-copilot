"""Arq tasks keyed by persisted ``IngestJob.id``.

Document jobs own one immutable document version. A successful worker promotes that
version only when it is newer than the document's current version, so out-of-order
completion cannot roll a document back.
"""

import asyncio
import logging
import time
import uuid
from pathlib import Path
from collections.abc import Awaitable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from arq import Retry
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import SessionLocal
from app.graph.builder import build_graph, current_graph_source_fingerprint
from app.ingestion.base import PermanentIngestionError
from app.ingestion.pipeline import IngestionResult, run_ingestion
from app.ingestion.antivirus import AntivirusUnavailable, MalwareDetected, scan_with_clamav
from app.models.document import Document, DocumentVersion
from app.models.agent import Approval
from app.models.ingest_job import IngestJob
from app.models.knowledge_base import KnowledgeBase
from app.observability.budget import ModelBudgetExceededError
from app.observability.cost_context import CostAttribution, reset_cost_attribution, set_cost_attribution
from app.observability.context import bind_context, reset_context
from app.observability.metrics import (
    observe_worker_job,
    observe_worker_retry,
    set_oldest_pending_approval,
    set_worker_queue_backlog,
    set_worker_queue_oldest_age,
    set_ingest_governance_backlog,
)
from app.observability.operational_state import refresh_operational_freshness
from app.services.agent_run_service import cleanup_expired_approvals
from app.services.document_service import restore_cancelled_document, supersede_older_pending_versions
from app.services.feedback_fix_link import on_fix_content_changed
from app.services.graph_job_service import (
    GraphJobEnqueueError,
    create_and_enqueue_graph_job,
)
from app.services.settings_service import get_effective_settings
from app.services.memory_service import expire_memories
from app.services.demo_service import (
    cleanup_expired_demo_data,
    demo_runtime_settings,
    is_demo_knowledge_base,
)
from app.services.model_price_service import ModelPriceError, sync_models_dev_candidates
from app.services.workspace_ai_policy import resolve_workspace_runtime_settings
from app.worker.queue import (
    enqueue_extract_graph,
    enqueue_ingest,
    enqueue_reindex,
    enqueue_reparse,
)

logger = logging.getLogger(__name__)
MAX_JOB_TRIES = 3
RETRY_DEFER_SECONDS = 1


def _stale_cutoff() -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=max(30, settings.worker_stale_job_seconds))


def _initial_dispatch_ids(cutoff: datetime):
    """Lease clean document jobs not yet claimed, including commit-before-enqueue crashes.

    Both cron tasks and startup share the same queue. Rate-limit retries by
    last dispatch, not creation time: an old Redis backlog must not occupy
    every batch. A deferred graph build has a different dispatch contract.
    """
    due_since = func.coalesce(IngestJob.started_at, IngestJob.created_at)
    return (
        select(IngestJob.id)
        .join(DocumentVersion, DocumentVersion.id == IngestJob.document_version_id)
        .where(
            IngestJob.status == "pending",
            IngestJob.attempts == 0,
            DocumentVersion.document_id == IngestJob.document_id,
            DocumentVersion.scan_status == "clean",
            due_since < cutoff,
        )
        .order_by(due_since, IngestJob.id)
        .limit(20)
        .with_for_update(of=IngestJob, skip_locked=True)
    )


async def scan_pending_uploads(ctx: dict) -> dict:
    """Retry quarantined uploads; scanner outages leave durable state pending."""

    del ctx
    queued: list[tuple[str, str]] = []
    clean = infected = failed = 0
    async with SessionLocal() as db:
        pending = (
            select(IngestJob.id, IngestJob.type)
            .join(DocumentVersion, DocumentVersion.id == IngestJob.document_version_id)
            .where(
                IngestJob.status == "pending",
                IngestJob.started_at.is_(None),  # recovery leases have their own dispatcher
            )
            .order_by(IngestJob.created_at.asc(), IngestJob.id.asc())
            .limit(20)
        )
        # A quarantined backlog or scanner outage must not starve jobs that
        # have already passed scanning and only need a Redis delivery.
        ready = (
            await db.execute(
                update(IngestJob)
                .where(IngestJob.id.in_(_initial_dispatch_ids(_stale_cutoff())))
                .values(started_at=datetime.now(timezone.utc))
                .returning(IngestJob.id, IngestJob.type)
            )
        ).all()
        queued.extend((str(job_id), job_type) for job_id, job_type in ready)
        rows = (
            await db.execute(
                pending.add_columns(
                    IngestJob.document_id,
                    DocumentVersion.id,
                    DocumentVersion.file_path,
                ).where(DocumentVersion.scan_status == "pending")
            )
        ).all()
        await db.commit()

        for job_id, job_type, document_id, version_id, file_path in rows:
            try:
                data = await asyncio.to_thread(Path(file_path).read_bytes)
                await scan_with_clamav(data)
            except AntivirusUnavailable:
                break
            except MalwareDetected:
                locked = await _lock_pending_scan(db, job_id, version_id)
                if locked is not None:
                    job, version = locked
                    document = await db.get(
                        Document, document_id, with_for_update=True, populate_existing=True
                    )
                    version.scan_status = "infected"
                    version.scan_error = "malware_detected"
                    version.scanned_at = datetime.now(timezone.utc)
                    job.status = "completed"
                    job.error = "malware_detected"
                    job.finished_at = datetime.now(timezone.utc)
                    if document is not None and document.current_version_id is None:
                        document.status = "rejected"
                    await db.commit()
                    infected += 1
                continue
            except (OSError, ValueError):
                locked = await _lock_pending_scan(db, job_id, version_id)
                if locked is not None:
                    job, version = locked
                    version.scan_status = "failed"
                    version.scan_error = "original_read_failed"
                    job.status = "failed"
                    job.error = "original_read_failed"
                    job.finished_at = datetime.now(timezone.utc)
                    await db.commit()
                    failed += 1
                continue

            locked = await _lock_pending_scan(db, job_id, version_id)
            if locked is None:
                continue
            job, version = locked
            version.scan_status = "clean"
            version.scan_error = None
            version.scanned_at = datetime.now(timezone.utc)
            job.started_at = version.scanned_at  # initial delivery lease, not an attempt
            await db.commit()
            queued.append((str(job.id), job_type))
            clean += 1

    enqueue_by_type = _job_enqueuers()
    for job_id, job_type in queued:
        await enqueue_by_type[job_type](job_id)
    return {"clean": clean, "infected": infected, "failed": failed, "queued": len(queued)}


async def _lock_pending_scan(
    db: AsyncSession, job_id: uuid.UUID, version_id: uuid.UUID
) -> tuple[IngestJob, DocumentVersion] | None:
    # A scan runs outside the transaction; cancellation or another scanner
    # can change these rows before its result is ready.
    job = await db.get(IngestJob, job_id, with_for_update=True, populate_existing=True)
    version = await db.get(DocumentVersion, version_id, with_for_update=True, populate_existing=True)
    if (
        job is None or version is None or job.status != "pending"
        or job.started_at is not None or version.scan_status != "pending"
    ):
        await db.rollback()
        return None
    return job, version


def _job_enqueuers():
    return {
        "ingest": enqueue_ingest,
        "reindex": enqueue_reindex,
        "reparse": enqueue_reparse,
        "extract_graph": enqueue_extract_graph,
    }


class JobCancellationRequested(RuntimeError):
    code = "job_cancelled"


class JobAttemptLost(RuntimeError):
    pass


async def _lock_running_attempt(
    db: AsyncSession, job_id: uuid.UUID, attempt: int
) -> IngestJob:
    """Fence writes in the same transaction, before dirty ORM state can flush."""
    job = await db.get(
        IngestJob, job_id, with_for_update=True, populate_existing=True,
        execution_options={"autoflush": False},
    )
    if job is None or job.attempts != attempt:
        raise JobAttemptLost("job attempt superseded")
    if job.status == "cancel_requested":
        raise JobCancellationRequested("job cancellation requested")
    if job.status != "running":
        raise JobAttemptLost("job attempt is no longer running")
    return job


def _complete_job_cancellation(job: IngestJob, now: datetime) -> None:
    job.status = "cancelled"
    job.retryable = False
    job.heartbeat_at = now
    job.finished_at = now
    job.progress_seq = (job.progress_seq or 0) + 1


async def _persist_job_progress(job_id: uuid.UUID, attempt: int, progress: int) -> bool:
    """Publish monotonic progress in a transaction independent of job work."""

    bounded = max(0, min(99, int(progress)))
    now = datetime.now(timezone.utc)
    async with SessionLocal() as progress_db:
        result = await progress_db.execute(
            update(IngestJob)
            .where(
                IngestJob.id == job_id, IngestJob.status == "running", IngestJob.attempts == attempt
            )
            .values(
                progress=func.greatest(IngestJob.progress, bounded),
                progress_seq=IngestJob.progress_seq + 1,
                heartbeat_at=now,
            )
        )
        await progress_db.commit()
    return bool(result.rowcount)


async def _persist_job_heartbeat(job_id: uuid.UUID, attempt: int) -> bool:
    now = datetime.now(timezone.utc)
    async with SessionLocal() as heartbeat_db:
        result = await heartbeat_db.execute(
            update(IngestJob)
            .where(
                IngestJob.id == job_id, IngestJob.status == "running", IngestJob.attempts == attempt
            )
            .values(
                progress_seq=IngestJob.progress_seq + 1,
                heartbeat_at=now,
            )
        )
        await heartbeat_db.commit()
    return bool(result.rowcount)


@asynccontextmanager
async def _job_heartbeat(job_id: uuid.UUID, attempt: int):
    stop = asyncio.Event()

    async def publish() -> None:
        interval = max(5, settings.worker_job_heartbeat_seconds)
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            if not await _persist_job_heartbeat(job_id, attempt):
                return

    task = asyncio.create_task(publish())
    try:
        yield
    finally:
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _observe_worker_job(
    job_type: str,
    operation: Awaitable[dict],
    *,
    job_id: str | None = None,
    request_id: str | None = None,
) -> dict:
    started = time.perf_counter()
    outcome = "failed"
    token = bind_context(request_id=request_id, job_id=job_id)
    try:
        result = await operation
        outcome = str(result.get("status") or "completed")
        return result
    except Retry:
        outcome = "retry"
        raise
    finally:
        observe_worker_job(
            job_type=job_type,
            outcome=outcome,
            duration_seconds=time.perf_counter() - started,
        )
        reset_context(token)


async def expire_memory_records(ctx: dict) -> dict:
    """每日过期清理；状态保留以支持时间线和审计，而非删除历史。"""
    async def execute() -> dict:
        async with SessionLocal() as db:
            expired = await expire_memories(db)
            await db.commit()
        return {"status": "completed", "expired": expired}

    return await _observe_worker_job("expire_memories", execute())


async def cleanup_message_traces(ctx: dict) -> dict:
    """Daily removal of expired answer traces (G-11, D-11)."""
    async def execute() -> dict:
        from app.services.message_trace_service import delete_expired_message_traces

        async with SessionLocal() as db:
            deleted = await delete_expired_message_traces(db)
        return {"status": "completed", "deleted": deleted}

    return await _observe_worker_job("cleanup_message_traces", execute())


async def sample_answer_quality(ctx: dict, day: str | None = None, force: bool = False) -> dict:
    """Daily online quality sampling of yesterday's answers (Q-12), then retention.

    Off unless ``quality_sampling_enabled``; an operator can enqueue it with
    ``force=True`` and a ``day`` (ISO date) to sample one day by hand.
    """
    async def execute() -> dict:
        from datetime import date as _date

        from app.services.quality_sample_service import (
            delete_expired_quality_samples,
            sample_answer_quality as run_sampling,
        )

        async with SessionLocal() as db:
            result = await run_sampling(
                db, day=_date.fromisoformat(day) if day else None, force=force
            )
            result["expired_deleted"] = await delete_expired_quality_samples(db)
        return result

    return await _observe_worker_job("sample_answer_quality", execute())


async def cleanup_demo_sessions(ctx: dict) -> dict:
    """Clear expired sid-scoped demo data once an hour and after worker boot."""
    async def execute() -> dict:
        async with SessionLocal() as db:
            removed = await cleanup_expired_demo_data(db)
        return {"status": "completed", **removed}

    return await _observe_worker_job("cleanup_demo_sessions", execute())


async def reap_expired_approvals(ctx: dict) -> dict:
    """Reap pending approvals past their TTL once every reaper interval."""
    async def execute() -> dict:
        async with SessionLocal() as db:
            result = await cleanup_expired_approvals(db)
        return {"status": "completed", **result}

    return await _observe_worker_job("reap_expired_approvals", execute())


async def refresh_model_price_catalog(ctx: dict) -> dict:
    """Refresh candidates only; approved prices are never changed by the cron job."""
    async def execute() -> dict:
        async with SessionLocal() as db:
            try:
                result = await sync_models_dev_candidates(db)
                await db.commit()
                return {"status": "completed", **result.model_dump()}
            except ModelPriceError as exc:
                await db.rollback()
                logger.warning("model price catalog refresh failed: %s", exc.code)
                return {"status": "failed", "reason": exc.code}

    return await _observe_worker_job("refresh_model_prices", execute())


async def refresh_operational_metrics(ctx: dict) -> dict:
    """Refresh low-cardinality operational gauges from durable local state."""

    async def execute() -> dict:
        async with SessionLocal() as db:
            oldest = await db.scalar(
                select(func.min(Approval.created_at)).where(Approval.status == "pending")
            )
            queue_backlog = int(
                await db.scalar(
                    select(func.count(IngestJob.id)).where(IngestJob.status == "pending")
                )
                or 0
            )
            queue_oldest = await db.scalar(
                select(func.min(IngestJob.created_at)).where(
                    IngestJob.status == "pending"
                )
            )
            review_count = int(
                await db.scalar(
                    select(func.count(DocumentVersion.id)).where(
                        DocumentVersion.review_status == "pending"
                    )
                )
                or 0
            )
            review_oldest = await db.scalar(
                select(func.min(DocumentVersion.created_at)).where(
                    DocumentVersion.review_status == "pending"
                )
            )
            scan_pending = int(
                await db.scalar(
                    select(func.count(DocumentVersion.id)).where(
                        DocumentVersion.scan_status == "pending"
                    )
                )
                or 0
            )
            failed_indexed = int(
                await db.scalar(
                    select(func.count(DocumentVersion.id)).where(
                        DocumentVersion.quality_status == "failed",
                        DocumentVersion.index_status == "indexed",
                    )
                )
                or 0
            )
        if oldest is None:
            approval_age = 0.0
        else:
            if oldest.tzinfo is None:
                oldest = oldest.replace(tzinfo=timezone.utc)
            approval_age = max(0.0, (datetime.now(timezone.utc) - oldest).total_seconds())
        set_oldest_pending_approval(approval_age)
        if queue_oldest is None:
            queue_age = 0.0
        else:
            if queue_oldest.tzinfo is None:
                queue_oldest = queue_oldest.replace(tzinfo=timezone.utc)
            queue_age = max(
                0.0, (datetime.now(timezone.utc) - queue_oldest).total_seconds()
            )
        set_worker_queue_backlog(queue_backlog, queue="provider_jobs")
        set_worker_queue_oldest_age(queue_age, queue="provider_jobs")
        if review_oldest is None:
            review_age = 0.0
        else:
            if review_oldest.tzinfo is None:
                review_oldest = review_oldest.replace(tzinfo=timezone.utc)
            review_age = max(
                0.0, (datetime.now(timezone.utc) - review_oldest).total_seconds()
            )
        set_ingest_governance_backlog(
            review_count=review_count,
            review_oldest_seconds=review_age,
            scan_pending=scan_pending,
            failed_indexed=failed_indexed,
        )
        freshness = refresh_operational_freshness()
        return {
            "status": "completed",
            "approval_age": approval_age,
            "queue_backlog": queue_backlog,
            "queue_oldest_age": queue_age,
            "document_review_count": review_count,
            "document_review_oldest_age": review_age,
            "scan_pending": scan_pending,
            "failed_indexed": failed_indexed,
            **freshness,
        }

    return await _observe_worker_job("refresh_operational_metrics", execute())


async def _converge_pending_recovery_failure(
    job_id: uuid.UUID,
    *,
    attempt: int,
    lease_started_at: datetime,
    reason: str,
) -> bool:
    """Close an unqueued recovery lease without touching a newer generation."""

    async with SessionLocal() as recovery_db:
        locked = await recovery_db.get(IngestJob, job_id, with_for_update=True)
        if (
            locked is None
            or locked.status != "pending"
            or int(locked.attempts or 0) != attempt
            or locked.started_at != lease_started_at
        ):
            await recovery_db.rollback()
            return False
        locked.status = "failed"
        locked.retryable = locked.type == "extract_graph"
        locked.failure_kind = "enqueue_failed"
        if locked.error is None:
            locked.error = reason[:2000]
        locked.started_at = None
        locked.finished_at = datetime.now(timezone.utc)
        locked.progress_seq = (locked.progress_seq or 0) + 1
        await recovery_db.commit()
        return True


async def recover_stale_jobs(ctx: dict) -> dict:
    """Recover abandoned execution/dispatch leases and finish abandoned cancellations."""

    cutoff = _stale_cutoff()
    recovered: list[tuple[uuid.UUID, str, int, datetime]] = []
    failed = cancelled = 0
    async with SessionLocal() as db:
        jobs = list(
            await db.scalars(
                select(IngestJob)
                .where(
                    or_(
                        and_(
                            IngestJob.status.in_(("running", "cancel_requested")),
                            IngestJob.heartbeat_at < cutoff,
                        ),
                        and_(
                            IngestJob.status == "pending",
                            IngestJob.attempts > 0,
                            IngestJob.started_at < cutoff,
                        ),
                        IngestJob.id.in_(_initial_dispatch_ids(cutoff)),
                    ),
                )
                .with_for_update(skip_locked=True)
            )
        )
        now = datetime.now(timezone.utc)
        for job in jobs:
            if job.status == "cancel_requested":
                _complete_job_cancellation(job, now)
                await restore_cancelled_document(db, job)
                cancelled += 1
                continue
            if job.status == "pending" and job.attempts == 0:
                # Reserve only delivery. The first accepted worker still owns
                # attempt 1, even when a previous enqueue lost its acknowledgement.
                job.started_at = now
                recovered.append((job.id, job.type, 0, now))
                continue
            job.progress_seq = (job.progress_seq or 0) + 1
            job.heartbeat_at = now
            if job.status == "pending":
                # The worker never claimed this reserved attempt. Re-dispatch
                # the same generation instead of consuming another attempt.
                job.started_at = now
                recovered.append((job.id, job.type, job.attempts, now))
            elif job.attempts >= MAX_JOB_TRIES:
                job.status = "failed"
                job.retryable = False
                job.failure_kind = "exhausted"
                if job.error is None:
                    job.error = "worker heartbeat expired; retry limit reached"
                job.finished_at = now
                failed += 1
            else:
                next_attempt = max(0, int(job.attempts or 0)) + 1
                job.status = "pending"
                job.retryable = True
                job.failure_kind = "auto_retry"
                job.finished_at = None
                job.started_at = now
                # A recovered job re-enters as a brand-new arq job (force=True),
                # so job_try restarts at 1 and _claim_job_attempt's max() would
                # leave attempts unchanged. Advance it here so the recovered run
                # derives a fresh provider call identity instead of replaying the
                # dead attempt's still-'reserved' ledger entry (its 15 minute TTL
                # far outlives the 120 second stale window). This also bounds the
                # recovery loop, which otherwise could requeue the same attempt
                # every stale sweep forever.
                job.attempts = next_attempt
                recovered.append((job.id, job.type, next_attempt, now))
        await db.commit()

    enqueue_by_type = _job_enqueuers()
    enqueued = 0
    for job_id, job_type, next_attempt, lease_started_at in recovered:
        enqueue = enqueue_by_type.get(job_type)
        if enqueue is None:
            await _converge_pending_recovery_failure(
                job_id,
                attempt=next_attempt,
                lease_started_at=lease_started_at,
                reason=f"worker recovery enqueue unsupported job type: {job_type}",
            )
            continue
        if next_attempt == 0:
            try:
                # The original Arq id deduplicates delivery before and after a crash.
                await enqueue(str(job_id))
            except Exception:
                # This may already be in Redis. Leave the lease retryable without
                # overwriting a concurrent claim, cancellation or completion.
                logger.warning("Initial dispatch delayed for job %s", job_id)
                continue
            enqueued += 1
            continue
        try:
            await enqueue(
                str(job_id),
                force=True,
                force_recovery=True,
                force_recovery_attempt=next_attempt,
            )
        except Exception as exc:  # noqa: BLE001 - converge the durable lease before surfacing
            await _converge_pending_recovery_failure(
                job_id,
                attempt=next_attempt,
                lease_started_at=lease_started_at,
                reason=f"worker recovery enqueue failed: {exc}",
            )
            continue
        enqueued += 1
    return {"status": "completed", "recovered": enqueued, "failed": failed, "cancelled": cancelled}


def _legacy_payload() -> dict:
    return {"status": "skipped", "reason": "legacy payload"}


def _job_try(ctx: dict) -> int:
    try:
        return max(1, int(ctx.get("job_try") or 1))
    except (TypeError, ValueError):
        return 1


def _force_recovery_base(
    force_recovery: bool,
    force_recovery_attempt: int | None,
) -> tuple[int | None, str | None]:
    if not force_recovery:
        if force_recovery_attempt is not None:
            return None, "force_recovery_attempt requires force_recovery=True"
        return None, None
    if (
        not isinstance(force_recovery_attempt, int)
        or isinstance(force_recovery_attempt, bool)
        or force_recovery_attempt <= 0
    ):
        return None, "force_recovery requires a positive force_recovery_attempt"
    return force_recovery_attempt, None


def _claim_job_attempt(
    job: IngestJob,
    ctx: dict,
    *,
    force_recovery: bool = False,
    force_recovery_attempt: int | None = None,
) -> str | None:
    """Return a skip reason or claim the exact persisted attempt generation."""
    current_try = _job_try(ctx)
    recovery_base, marker_error = _force_recovery_base(
        force_recovery, force_recovery_attempt
    )
    if marker_error is not None:
        return f"invalid force recovery marker: {marker_error}"
    if getattr(job, "failure_kind", None) == "retried":
        return "job replaced by manual retry"
    if job.status == "failed" and not job.retryable and job.failure_kind == "enqueue_failed":
        return "job delivery already closed"
    if job.status == "completed":
        return "job already completed"
    if job.status == "cancel_requested":
        _complete_job_cancellation(job, datetime.now(timezone.utc))
        return "job cancellation requested"
    if job.status == "cancelled":
        return "job already cancelled for this attempt"
    if recovery_base is not None:
        if job.status == "running":
            return "job already running for this force recovery"
        expected_attempt = recovery_base + current_try - 1
        current_attempt = max(0, int(job.attempts or 0))
        if job.status == "pending":
            if current_attempt > expected_attempt:
                return "old force recovery marker"
            if current_attempt < expected_attempt:
                return "invalid force recovery marker: pending generation is behind"
            if current_try != 1:
                return "invalid force recovery marker: pending requires job_try=1"
            job.attempts = expected_attempt
            return None
        if job.status == "failed":
            if current_attempt > expected_attempt:
                return "old force recovery marker"
            if current_attempt == expected_attempt:
                return "duplicate force recovery delivery"
            if current_attempt < expected_attempt - 1:
                return "invalid force recovery marker: failed generation is behind"
            if current_try < 2:
                return "invalid force recovery marker: failed retry requires job_try>=2"
            job.attempts = expected_attempt
            return None
        return f"job already {job.status} for this force recovery"
    if job.status == "pending" and job.started_at is not None and job.attempts > 0:
        return "pending attempt requires force recovery marker"
    if job.status in {"running", "failed"} and current_try <= job.attempts:
        return f"job already {job.status} for this attempt"
    job.attempts = max(job.attempts, current_try)
    return None


def _raise_retryable(exc: Exception, ctx: dict, job_type: str) -> None:
    if _job_try(ctx) < MAX_JOB_TRIES:
        observe_worker_retry(job_type=job_type)
        raise Retry(defer=RETRY_DEFER_SECONDS) from exc
    raise exc


async def _run(
    ctx: dict,
    job_id_str: str,
    job_type: str,
    legacy_version_id: str | None = None,
    *,
    force_recovery: bool = False,
    force_recovery_attempt: int | None = None,
) -> dict:
    if legacy_version_id is not None:
        return _legacy_payload()
    try:
        job_id = uuid.UUID(job_id_str)
    except (TypeError, ValueError):
        return _legacy_payload()

    async with SessionLocal() as db:
        # The row lock makes claiming a job conditional without exposing another worker state.
        job = await db.get(IngestJob, job_id, with_for_update=True)
        if job is None:
            return _legacy_payload()
        if job.type != job_type:
            return {"status": "skipped", "reason": "job type mismatch"}
        cancellation_requested = job.status == "cancel_requested"
        skip_reason = _claim_job_attempt(
            job,
            ctx,
            force_recovery=force_recovery,
            force_recovery_attempt=force_recovery_attempt,
        )
        if skip_reason is not None:
            if job.status == "cancelled":
                if cancellation_requested:
                    await restore_cancelled_document(db, job)
                await db.commit()
                return {"status": "cancelled", "job_id": job_id_str}
            return {"status": "skipped", "reason": skip_reason}
        if job.document_id is None or job.document_version_id is None:
            preflight_reason = "document job is missing document or version identity"
            job.status = "failed"
            if job.error is None:
                job.error = preflight_reason
            job.retryable = False
            job.finished_at = datetime.now(timezone.utc)
            await db.commit()
            return {"status": "failed", "job_id": job_id_str, "reason": preflight_reason}

        document_id = job.document_id
        version_id = job.document_version_id
        document = await db.get(Document, document_id)
        version = await db.get(DocumentVersion, version_id)
        if document is None or version is None or version.document_id != document_id:
            preflight_reason = "job document or version not found"
            job.status = "failed"
            if job.error is None:
                job.error = preflight_reason
            job.retryable = False
            job.finished_at = datetime.now(timezone.utc)
            await db.commit()
            return {"status": "failed", "job_id": job_id_str, "reason": preflight_reason}
        if (version.scan_status or "clean") != "clean":
            preflight_reason = "document version has not passed upload scanning"
            job.status = "failed"
            if job.error is None:
                job.error = preflight_reason
            job.retryable = False
            job.finished_at = datetime.now(timezone.utc)
            job.progress_seq = (job.progress_seq or 0) + 1
            await db.commit()
            return {"status": "failed", "job_id": job_id_str, "reason": preflight_reason}
        kb = await db.get(KnowledgeBase, document.knowledge_base_id)
        if isinstance(db, AsyncSession) and (kb is None or kb.workspace_id is None):
            preflight_reason = "knowledge base workspace not found"
            job.status = "failed"
            if job.error is None:
                job.error = "knowledge base workspace not found"
            job.retryable = False
            job.finished_at = datetime.now(timezone.utc)
            await db.commit()
            return {"status": "failed", "job_id": job_id_str, "reason": preflight_reason}

        attempt = job.attempts
        last_report_progress = int(job.progress or 0)
        last_report_at = time.monotonic()

        async def report(progress: int) -> None:
            nonlocal last_report_progress, last_report_at
            bounded = max(0, min(99, int(progress)))
            now_mono = time.monotonic()
            if (
                bounded < last_report_progress + 2
                and now_mono - last_report_at < 1.0
            ):
                return
            if isinstance(db, AsyncSession):
                if not await _persist_job_progress(job_id, attempt, bounded):
                    raise JobAttemptLost("job attempt is no longer writable")
            else:
                job.progress = max(job.progress or 0, bounded)
            last_report_progress = max(last_report_progress, bounded)
            last_report_at = now_mono

        async def before_write() -> None:
            await _lock_running_attempt(db, job_id, attempt)
            # The final chunk writes reference both parent and version. Lock
            # the parent before any autoflush or FK lock, as in manual publish.
            await db.get(
                Document, document_id, with_for_update=True, execution_options={"autoflush": False}
            )

        job.status = "running"
        job.started_at = datetime.now(timezone.utc)
        job.heartbeat_at = job.started_at
        job.progress = max(int(job.progress or 0), 10)
        job.progress_seq = (job.progress_seq or 0) + 1
        job.retryable = False
        job.failure_kind = None
        job.finished_at = None
        if document.current_version_id is None:
            document.status = "parsing"
        await db.commit()

        attribution_token = None
        try:
            ingest_kwargs = {"version_id": version_id, "progress_cb": report}
            if isinstance(db, AsyncSession):
                assert kb is not None and kb.workspace_id is not None
                runtime_settings, _ = await resolve_workspace_runtime_settings(
                    db, kb.workspace_id, await get_effective_settings(db)
                )
                if is_demo_knowledge_base(kb):
                    runtime_settings = demo_runtime_settings(runtime_settings)
                ingest_kwargs["runtime_settings"] = runtime_settings
                ingest_kwargs["before_write"] = before_write
                job_key = str(job_id)
                attribution_token = set_cost_attribution(
                    CostAttribution(
                        workspace_id=kb.workspace_id,
                        user_id=job.initiating_user_id,
                        request_id=job_key,
                        logical_request_key=job_key,
                        # job_id is stable across bounded retries; the persisted
                        # attempt keeps each retry's provider call identity distinct.
                        # max() guards the pre-claim 0 without folding it into
                        # attempt 1's key space.
                        logical_request_attempt=attempt,
                        allow_user_budget_overdraft=job.allow_user_budget_overdraft,
                    )
                )
            async with _job_heartbeat(job_id, attempt):
                ingestion = await run_ingestion(db, document, **ingest_kwargs)
                # Compatibility with test doubles and rolling workers while the
                # additive migration/application rollout is in progress.
                if isinstance(ingestion, int):
                    ingestion = IngestionResult("indexed", ingestion)
                n_chunks = ingestion.chunk_count
            if attribution_token is not None:
                reset_cost_attribution(attribution_token)
                attribution_token = None

            job = await _lock_running_attempt(db, job_id, attempt)
            # Another job may have promoted a newer version while ingestion ran.
            # FOR UPDATE acquires the lock but does not refresh an ORM identity
            # already loaded by this session; compare the committed pointer.
            # Promotion, job completion and document status share one transaction.
            document = await db.get(
                Document, document_id, with_for_update=True, populate_existing=True
            )
            target_version = await db.get(DocumentVersion, version_id)
            if document is None or target_version is None:
                raise RuntimeError("job target disappeared before version promotion")
            promoted = False
            if ingestion.indexed:
                # The policy is read inside the final transaction so an owner
                # switching the knowledge base to acceptance while this job ran
                # still gates this version.
                policy_kb = await db.get(
                    KnowledgeBase, document.knowledge_base_id, populate_existing=True
                )
                publish_policy = getattr(policy_kb, "publish_policy", None) or "auto"
                corrections_report = (
                    (target_version.parse_metadata or {}).get("corrections")
                    if isinstance(target_version.parse_metadata, dict)
                    else None
                )
                unapplied_corrections = int(
                    (corrections_report or {}).get("unapplied") or 0
                )
                needs_acceptance = publish_policy == "review" or unapplied_corrections > 0
                if needs_acceptance and target_version.publish_status != "published":
                    # Indexed but not serving users until an owner accepts it.
                    # A corrected version whose fixes no longer match the parse
                    # never publishes itself, whatever the policy says.
                    target_version.is_current = False
                    target_version.publish_status = "pending"
                else:
                    current_version = (
                        await db.get(DocumentVersion, document.current_version_id)
                        if document.current_version_id is not None
                        else None
                    )
                    if current_version is None or target_version.version_no > current_version.version_no:
                        # Demotion and promotion remain in the same final transaction.
                        await db.execute(
                            update(DocumentVersion)
                            .where(
                                DocumentVersion.document_id == document_id,
                                DocumentVersion.is_current.is_(True),
                            )
                            .values(is_current=False)
                        )
                        await db.execute(
                            supersede_older_pending_versions(
                                document_id,
                                version_no=target_version.version_no,
                                exclude_id=target_version.id,
                            )
                        )
                        await db.flush()
                        target_version.is_current = True
                        first_publication = document.current_version_id is None
                        document.current_version_id = target_version.id
                        promoted = True
                        if isinstance(db, AsyncSession):
                            from app.services.evaluation_platform_service import record_evaluation_event
                            await record_evaluation_event(db, document.knowledge_base_id, "knowledge", f"published:{target_version.id}")
                        await on_fix_content_changed(
                            db,
                            document_id,
                            reason="superseded",
                            actor_id=job.initiating_user_id,
                        )
                        if first_publication and getattr(document, "supersedes_document_id", None):
                            await on_fix_content_changed(db, document.supersedes_document_id,
                                reason="applicability_changed", actor_id=job.initiating_user_id)
                    else:
                        target_version.is_current = (
                            target_version.id == document.current_version_id
                        )
                    if target_version.is_current:
                        target_version.publish_status = "published"
                        if target_version.published_at is None:
                            target_version.published_at = datetime.now(timezone.utc)
                    elif target_version.publish_status != "published":
                        target_version.publish_status = "superseded"
            job.status = "completed"
            job.progress = max(int(job.progress or 0), 100)
            job.progress_seq = (job.progress_seq or 0) + 1
            job.heartbeat_at = datetime.now(timezone.utc)
            job.retryable = False
            job.error = None
            job.finished_at = datetime.now(timezone.utc)
            if document.current_version_id is not None:
                document.status = "indexed"
            elif ingestion.indexed or ingestion.outcome == "review_required":
                # An indexed version awaiting acceptance is an owner decision,
                # not a technical failure.
                document.status = "review_required"
            else:
                document.status = "rejected"
            await db.commit()
        except Exception as exc:  # noqa: BLE001 - persist exact failure before bounded retry
            if attribution_token is not None:
                reset_cost_attribution(attribution_token)
                attribution_token = None
            try:
                await db.rollback()
                job = await db.get(IngestJob, job_id, with_for_update=True, populate_existing=True)
                if job is None or job.attempts != attempt:
                    return {"status": "skipped", "reason": "job attempt superseded"}
                if job.status == "completed":
                    return {
                        "status": "completed",
                        "job_id": job_id_str,
                        "document_id": str(document_id),
                        "chunks": n_chunks,
                    }
                if job.status not in {"running", "cancel_requested"}:
                    return {"status": "skipped", "reason": "job attempt is no longer running"}
                cancelled = job.status == "cancel_requested"
                now = datetime.now(timezone.utc)
                if cancelled:
                    _complete_job_cancellation(job, now)
                    await restore_cancelled_document(db, job)
                else:
                    document = await db.get(
                        Document, document_id, with_for_update=True, populate_existing=True
                    )
                    if document is not None:
                        document.status = (
                            "failed" if document.current_version_id is None else "indexed"
                        )
                    job.status = "failed"
                    if job.error is None:
                        job.error = str(exc)[:2000]
                    permanent = isinstance(exc, PermanentIngestionError)
                    job.retryable = not permanent and _job_try(ctx) < MAX_JOB_TRIES
                    job.failure_kind = "permanent" if permanent else (
                        "auto_retry" if job.retryable else "exhausted"
                    )
                    job.heartbeat_at = now
                    job.finished_at = now
                    job.progress_seq = (job.progress_seq or 0) + 1
                await db.commit()
                if cancelled:
                    return {"status": "cancelled", "job_id": job_id_str}
                if isinstance(exc, PermanentIngestionError):
                    # Same input, same outcome: record it and stop.
                    return {"status": "failed", "job_id": job_id_str, "reason": exc.code}
            except Exception:  # noqa: BLE001 - retry even when failure persistence also failed
                logger.exception("failed to persist document job %s failure", job_id)
            _raise_retryable(exc, ctx, job_type)
        finally:
            if attribution_token is not None:
                reset_cost_attribution(attribution_token)

        try:
            if isinstance(db, AsyncSession):
                assert kb is not None and kb.workspace_id is not None
                runtime_settings, _ = await resolve_workspace_runtime_settings(
                    db, kb.workspace_id, await get_effective_settings(db)
                )
            else:
                runtime_settings = await get_effective_settings(db)
            if (
                promoted
                and runtime_settings.get("graph_auto_build")
                and document.knowledge_base_id is not None
            ):
                await create_and_enqueue_graph_job(
                    db,
                    document.knowledge_base_id,
                    defer_seconds=settings.graph_auto_build_debounce_seconds,
                    initiating_user_id=job.initiating_user_id,
                    allow_user_budget_overdraft=job.allow_user_budget_overdraft,
                )
        except GraphJobEnqueueError as exc:
            logger.warning("auto graph build enqueue failed for job %s", exc.job.id)
        except Exception as exc:  # noqa: BLE001 - graph build is optional after ingestion
            logger.warning("auto graph build skipped: %s", exc)

        return {
            "status": "completed",
            "job_id": job_id_str,
            "document_id": str(document_id),
            "chunks": n_chunks,
            "outcome": ingestion.outcome,
            "publish_status": target_version.publish_status,
        }


async def ingest_document(
    ctx: dict,
    job_id: str,
    legacy_version_id: str | None = None,
    request_id: str | None = None,
    force_recovery: bool = False,
    force_recovery_attempt: int | None = None,
) -> dict:
    return await _observe_worker_job(
        "ingest",
        _run(
            ctx,
            job_id,
            "ingest",
            legacy_version_id,
            force_recovery=force_recovery,
            force_recovery_attempt=force_recovery_attempt,
        ),
        job_id=job_id,
        request_id=request_id,
    )


async def reindex_document(
    ctx: dict,
    job_id: str,
    legacy_version_id: str | None = None,
    request_id: str | None = None,
    force_recovery: bool = False,
    force_recovery_attempt: int | None = None,
) -> dict:
    return await _observe_worker_job(
        "reindex",
        _run(
            ctx,
            job_id,
            "reindex",
            legacy_version_id,
            force_recovery=force_recovery,
            force_recovery_attempt=force_recovery_attempt,
        ),
        job_id=job_id,
        request_id=request_id,
    )


async def reparse_document(
    ctx: dict,
    job_id: str,
    legacy_version_id: str | None = None,
    request_id: str | None = None,
    force_recovery: bool = False,
    force_recovery_attempt: int | None = None,
) -> dict:
    return await _observe_worker_job(
        "reparse",
        _run(
            ctx,
            job_id,
            "reparse",
            legacy_version_id,
            force_recovery=force_recovery,
            force_recovery_attempt=force_recovery_attempt,
        ),
        job_id=job_id,
        request_id=request_id,
    )


async def _extract_graph(
    ctx: dict,
    job_id: str,
    legacy_kb_id: str | None = None,
    *,
    force_recovery: bool = False,
    force_recovery_attempt: int | None = None,
) -> dict:
    """Build a graph for the exact persisted job; legacy payloads are never guessed."""
    if legacy_kb_id is not None:
        return _legacy_payload()
    try:
        graph_job_id = uuid.UUID(job_id)
    except (TypeError, ValueError):
        return _legacy_payload()

    async with SessionLocal() as db:
        job = await db.get(IngestJob, graph_job_id, with_for_update=True)
        if job is None:
            return _legacy_payload()
        if job.type != "extract_graph" or job.knowledge_base_id is None:
            return {"status": "skipped", "reason": "job type mismatch"}
        skip_reason = _claim_job_attempt(
            job,
            ctx,
            force_recovery=force_recovery,
            force_recovery_attempt=force_recovery_attempt,
        )
        if skip_reason is not None:
            if job.status == "cancelled":
                await db.commit()
                return {"status": "cancelled", "job_id": job_id}
            return {"status": "skipped", "reason": skip_reason}
        knowledge_base_id = job.knowledge_base_id
        kb = await db.get(KnowledgeBase, knowledge_base_id)
        if isinstance(db, AsyncSession) and (kb is None or kb.workspace_id is None):
            preflight_reason = "knowledge base workspace not found"
            job.status = "failed"
            if job.error is None:
                job.error = "knowledge base workspace not found"
            job.retryable = False
            job.finished_at = datetime.now(timezone.utc)
            await db.commit()
            return {"status": "failed", "job_id": job_id, "reason": preflight_reason}

        attempt = job.attempts
        last_report_progress = int(job.progress or 0)
        last_report_at = time.monotonic()

        async def report(progress: int) -> None:
            nonlocal last_report_progress, last_report_at
            bounded = max(0, min(99, int(progress)))
            now_mono = time.monotonic()
            if (
                bounded < last_report_progress + 2
                and now_mono - last_report_at < 1.0
            ):
                return
            if isinstance(db, AsyncSession):
                if not await _persist_job_progress(graph_job_id, attempt, bounded):
                    raise JobAttemptLost("job attempt is no longer writable")
            else:
                job.progress = max(job.progress or 0, bounded)
                await db.flush()
            last_report_progress = max(last_report_progress, bounded)
            last_report_at = now_mono

        job.status = "running"
        job.started_at = datetime.now(timezone.utc)
        job.heartbeat_at = job.started_at
        job.progress = max(int(job.progress or 0), 10)
        job.progress_seq = (job.progress_seq or 0) + 1
        job.retryable = False
        job.finished_at = None
        await db.commit()

        attribution_token = None
        source_before = None
        rescheduled = False
        try:
            if isinstance(db, AsyncSession):
                assert kb is not None and kb.workspace_id is not None
                runtime_settings, _ = await resolve_workspace_runtime_settings(
                    db, kb.workspace_id, await get_effective_settings(db)
                )
                job_key = str(graph_job_id)
                attribution_token = set_cost_attribution(
                    CostAttribution(
                        workspace_id=kb.workspace_id,
                        user_id=job.initiating_user_id,
                        request_id=job_key,
                        logical_request_key=job_key,
                        # Same rationale as the ingest path: the graph job id is
                        # stable across retries, the persisted attempt is not.
                        logical_request_attempt=attempt,
                        allow_user_budget_overdraft=job.allow_user_budget_overdraft,
                    )
                )
            else:
                runtime_settings = await get_effective_settings(db)
            if isinstance(db, AsyncSession):
                source_before = await current_graph_source_fingerprint(
                    db, knowledge_base_id
                )
            async with _job_heartbeat(graph_job_id, attempt):
                stats = await build_graph(
                    db,
                    knowledge_base_id,
                    runtime_settings=runtime_settings,
                    progress_cb=report,
                )
            if attribution_token is not None:
                reset_cost_attribution(attribution_token)
                attribution_token = None
            job = await _lock_running_attempt(db, graph_job_id, attempt)
            job.status = "completed"
            job.progress = max(int(job.progress or 0), 100)
            job.progress_seq = (job.progress_seq or 0) + 1
            job.heartbeat_at = datetime.now(timezone.utc)
            job.retryable = False
            job.error = None
            job.finished_at = datetime.now(timezone.utc)
            await db.commit()
            if isinstance(db, AsyncSession) and source_before is not None:
                source_after = await current_graph_source_fingerprint(
                    db, knowledge_base_id
                )
                if source_after != source_before:
                    await create_and_enqueue_graph_job(
                        db,
                        knowledge_base_id,
                        defer_seconds=settings.graph_auto_build_debounce_seconds,
                        initiating_user_id=job.initiating_user_id,
                        allow_user_budget_overdraft=job.allow_user_budget_overdraft,
                    )
                    rescheduled = True
        except Exception as exc:  # noqa: BLE001 - classify after persisting exact job
            if attribution_token is not None:
                reset_cost_attribution(attribution_token)
                attribution_token = None
            try:
                await db.rollback()
                job = await db.get(
                    IngestJob, graph_job_id, with_for_update=True, populate_existing=True
                )
                if job is None or job.attempts != attempt:
                    return {"status": "skipped", "reason": "job attempt superseded"}
                if job.status == "completed":
                    return {
                        "status": "completed",
                        "job_id": job_id,
                        "knowledge_base_id": str(knowledge_base_id),
                        **stats,
                    }
                if job.status not in {"running", "cancel_requested"}:
                    return {"status": "skipped", "reason": "job attempt is no longer running"}
                now = datetime.now(timezone.utc)
                if job.status == "cancel_requested":
                    _complete_job_cancellation(job, now)
                    await db.commit()
                    return {"status": "cancelled", "job_id": job_id}
                job.status = "failed"
                if job.error is None:
                    job.error = str(exc)[:2000]
                job.retryable = _job_try(ctx) < MAX_JOB_TRIES
                job.heartbeat_at = now
                job.finished_at = now
                job.progress_seq = (job.progress_seq or 0) + 1
                await db.commit()
            except Exception:  # noqa: BLE001 - retry even when failure persistence also failed
                logger.exception("failed to persist graph job %s failure", graph_job_id)
            if isinstance(exc, ModelBudgetExceededError):
                return {
                    "status": "failed",
                    "job_id": job_id,
                    "reason": "model budget exhausted",
                }
            _raise_retryable(exc, ctx, "extract_graph")
        finally:
            if attribution_token is not None:
                reset_cost_attribution(attribution_token)
        return {
            "status": "completed",
            "job_id": job_id,
            "knowledge_base_id": str(knowledge_base_id),
            "rescheduled": rescheduled,
            **stats,
        }


async def extract_graph(
    ctx: dict,
    job_id: str,
    legacy_kb_id: str | None = None,
    request_id: str | None = None,
    force_recovery: bool = False,
    force_recovery_attempt: int | None = None,
) -> dict:
    return await _observe_worker_job(
        "extract_graph",
        _extract_graph(
            ctx,
            job_id,
            legacy_kb_id,
            force_recovery=force_recovery,
            force_recovery_attempt=force_recovery_attempt,
        ),
        job_id=job_id,
        request_id=request_id,
    )
