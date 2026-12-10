"""Create and enqueue one active graph-build job per knowledge base."""

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncIterator

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import engine
from app.models.ingest_job import IngestJob
from app.worker.queue import enqueue_extract_graph


class GraphJobEnqueueError(RuntimeError):
    def __init__(self, job: IngestJob) -> None:
        super().__init__(job.error or "failed to enqueue graph build")
        self.job = job


def _advisory_lock_key(kb_id: uuid.UUID) -> int:
    return int.from_bytes(kb_id.bytes[:8], byteorder="big", signed=True)


@asynccontextmanager
async def _graph_enqueue_lock(
    db: AsyncSession, kb_id: uuid.UUID
) -> AsyncIterator[None]:
    """Serialize DB-create + Redis-enqueue across API and worker processes."""
    if not isinstance(db, AsyncSession):
        # Lightweight unit-test sessions rely on the database unique index contract.
        yield
        return

    lock_key = _advisory_lock_key(kb_id)
    async with engine.connect() as connection:
        await connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": lock_key})
        try:
            yield
        finally:
            await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})


async def _active_graph_job(db: AsyncSession, kb_id: uuid.UUID) -> IngestJob | None:
    return await db.scalar(
        select(IngestJob).where(
            IngestJob.knowledge_base_id == kb_id,
            IngestJob.type == "extract_graph",
            IngestJob.status.in_(["pending", "running"]),
        )
    )


async def create_and_enqueue_graph_job(
    db: AsyncSession,
    kb_id: uuid.UUID,
    *,
    defer_seconds: int = 0,
    initiating_user_id: uuid.UUID | None = None,
    allow_user_budget_overdraft: bool = False,
) -> tuple[IngestJob, bool]:
    """Return ``(job, created)`` and persist enqueue failures on the exact job."""
    async with _graph_enqueue_lock(db, kb_id):
        existing = await _active_graph_job(db, kb_id)
        if existing is not None:
            # A pending row with attempts=0 and started_at set is an enqueue lease. The
            # previous creator lost the process after committing the row; re-enqueueing
            # the same deterministic Arq id is safe whether Redis received it or not.
            if not (
                existing.status == "pending"
                and existing.attempts == 0
                and existing.started_at is not None
            ):
                return existing, False
            job = existing
            created = False
        else:
            job = IngestJob(
                id=uuid.uuid4(),
                knowledge_base_id=kb_id,
                document_id=None,
                document_version_id=None,
                type="extract_graph",
                status="pending",
                progress=0,
                attempts=0,
                initiating_user_id=initiating_user_id,
                allow_user_budget_overdraft=allow_user_budget_overdraft,
                # While pending, started_at acts as the short-lived enqueue lease.
                started_at=datetime.now(timezone.utc),
            )
            db.add(job)
            created = True
            try:
                await db.commit()
            except IntegrityError:
                # The partial unique index remains the final arbiter if older application
                # processes that do not take the advisory lock are still draining.
                await db.rollback()
                existing = await _active_graph_job(db, kb_id)
                if existing is None:
                    raise
                return existing, False

        try:
            if defer_seconds > 0:
                await enqueue_extract_graph(
                    str(job.id), defer_seconds=max(0, int(defer_seconds))
                )
            else:
                await enqueue_extract_graph(str(job.id))
        except Exception as exc:
            locked = await db.get(IngestJob, job.id, with_for_update=True)
            if locked is not None and locked.status == "pending" and locked.attempts == 0:
                locked.status = "failed"
                locked.error = str(exc)[:2000]
                locked.finished_at = datetime.now(timezone.utc)
                await db.commit()
                raise GraphJobEnqueueError(locked) from exc
            # A worker already claimed the deterministic job despite a lost enqueue
            # acknowledgement, so the requested build is alive and must not be failed.
            await db.rollback()
            return locked or job, created

        locked = await db.get(IngestJob, job.id, with_for_update=True)
        if locked is not None and locked.status == "pending" and locked.attempts == 0:
            locked.started_at = None
            await db.commit()
        else:
            await db.rollback()
        return locked or job, created
