import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import get_current_user, require_kb_permission
from app.models.document import Document
from app.models.ingest_job import IngestJob
from app.models.user import User
from app.schemas.document import IngestJobOut
from app.api_errors import api_error

router = APIRouter()


@router.get("/knowledge-bases/{kb_id}/jobs", response_model=list[IngestJobOut])
async def list_jobs(
    kb_id: uuid.UUID,
    status_filter: str | None = Query(default=None, alias="status"),
    document_id: uuid.UUID | None = None,
    latest_per_document: bool = False,
    limit: int | None = None,
    offset: int = 0,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[IngestJob]:
    await require_kb_permission(kb_id, user, db)
    filters = [
        or_(
            Document.knowledge_base_id == kb_id,
            IngestJob.knowledge_base_id == kb_id,
        )
    ]
    if status_filter:
        filters.append(IngestJob.status == status_filter)
    if document_id is not None:
        filters.append(IngestJob.document_id == document_id)

    if latest_per_document:
        ranked = (
            select(
                IngestJob.id.label("job_id"),
                func.row_number().over(
                    partition_by=IngestJob.document_id,
                    order_by=(IngestJob.created_at.desc(), IngestJob.id.desc()),
                ).label("document_rank"),
            )
            .outerjoin(Document, Document.id == IngestJob.document_id)
            .where(*filters, IngestJob.document_id.is_not(None))
            .subquery()
        )
        stmt = (
            select(IngestJob)
            .join(ranked, ranked.c.job_id == IngestJob.id)
            .where(ranked.c.document_rank == 1)
        )
    else:
        stmt = (
            select(IngestJob)
            .outerjoin(Document, Document.id == IngestJob.document_id)
            .where(*filters)
        )
    stmt = stmt.order_by(IngestJob.created_at.desc(), IngestJob.id.desc())
    if limit is not None:
        stmt = stmt.limit(max(1, min(limit, 200)))
    if offset:
        stmt = stmt.offset(max(0, offset))
    rows = await db.scalars(stmt)
    return list(rows)


@router.get("/jobs/{job_id}", response_model=IngestJobOut)
async def get_job(
    job_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> IngestJob:
    job = await db.get(IngestJob, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    kb_id = job.knowledge_base_id
    if kb_id is None and job.document_id is not None:
        document = await db.get(Document, job.document_id)
        kb_id = document.knowledge_base_id if document is not None else None
    if kb_id is not None:
        await require_kb_permission(kb_id, user, db)
    return job


@router.post("/jobs/{job_id}/cancel", response_model=IngestJobOut)
async def cancel_job(
    job_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> IngestJob:
    job = await db.get(IngestJob, job_id, with_for_update=True)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    kb_id = job.knowledge_base_id
    if kb_id is None and job.document_id is not None:
        document = await db.get(Document, job.document_id)
        kb_id = document.knowledge_base_id if document is not None else None
    if kb_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job target not found")
    await require_kb_permission(kb_id, user, db, levels=("write", "owner"))
    if job.status not in {"pending", "running"}:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "job_not_cancellable",
            "当前任务已经结束，不能取消。",
        )
    now = datetime.now(timezone.utc)
    if job.status == "pending":
        job.status = "cancelled"
        job.finished_at = now
    else:
        job.status = "cancel_requested"
    job.heartbeat_at = now
    job.progress_seq = (job.progress_seq or 0) + 1
    job.retryable = False
    job.error = "job cancellation requested"
    await db.commit()
    await db.refresh(job)
    return job
