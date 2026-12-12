import uuid
from pathlib import Path
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import get_current_user, require_kb_permission
from app.models.document import Document, DocumentVersion
from app.services import document_service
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
    if job.status == "cancelled":
        await document_service.restore_cancelled_document(db, job)
    await db.commit()
    await db.refresh(job)
    return job


@router.post("/jobs/{job_id}/retry", response_model=IngestJobOut)
async def retry_job(job_id: uuid.UUID, user: User = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)) -> IngestJob:
    # Budget preflight ends the read transaction. Re-lock and recheck below
    # because another caller can dispatch the successor during this check.
    from app.api.v1.documents import _ensure_can_start_job

    previous = await db.get(IngestJob, job_id)
    if not previous or not previous.document_id:
        raise HTTPException(404, "Document job not found")
    kb_id = await db.scalar(select(Document.knowledge_base_id).where(Document.id == previous.document_id))
    if kb_id is None:
        raise HTTPException(404, "Document not found")
    await require_kb_permission(kb_id, user, db, levels=("owner",))
    budget_checked = previous.manual_retry_allowed
    if budget_checked:
        await _ensure_can_start_job(db, user)

    # One successor per failed job. The source job id is the idempotency key.
    source = await db.get(IngestJob, job_id, with_for_update=True, populate_existing=True)
    if not source or not source.document_id:
        raise HTTPException(404, "Document job not found")
    document = await db.get(Document, source.document_id, with_for_update=True)
    if not document or document.knowledge_base_id != kb_id:
        raise HTTPException(404, "Document not found")
    existing = await db.scalar(select(IngestJob).where(IngestJob.retry_of_id == job_id))
    if existing:
        return existing
    enqueue = {"ingest": document_service.enqueue_ingest,
               "reindex": document_service.enqueue_reindex,
               "reparse": document_service.enqueue_reparse}.get(source.type)
    if source.retryable:
        raise api_error(409, "automatic_retry_pending", "任务正在自动恢复，请等待重试结束。")
    if not budget_checked or not source.manual_retry_allowed or not enqueue:
        raise api_error(409, "job_not_retryable", "此任务不能手动重试。")
    version = await db.get(DocumentVersion, source.document_version_id, with_for_update=True)
    if (not version or version.document_id != document.id or version.scan_status != "clean"
            or version.is_current or version.publish_status in {"pending", "published", "rejected", "superseded"}
            or version.review_status in {"rejected", "pending"} or version.quality_status == "failed"
            or version.duplicate_of_version_id or not Path(version.file_path).is_file()):
        raise api_error(409, "job_source_unavailable", "原版本已不可重试，请检查源文件和审核状态。")
    if await db.scalar(select(IngestJob.id).where(
            IngestJob.document_version_id == version.id,
            IngestJob.status.in_(("pending", "running", "cancel_requested")))):
        raise api_error(409, "job_already_active", "该版本已有任务正在执行。")
    job = IngestJob(document_id=document.id, document_version_id=version.id,
                    type=source.type, retry_of_id=source.id, initiating_user_id=user.id,
                    allow_user_budget_overdraft=True, status="pending")
    db.add(job)
    source.failure_kind = "retried"
    if not document.current_version_id:
        document.status = "pending"
    await db.flush()
    await document_service.record_audit_log(
        db, actor_id=user.id, action="document.retry", resource_type="ingest_job",
        resource_id=job.id, metadata={"source_job_id": str(job_id), "version_id": str(version.id)},
        commit=False)
    await db.commit()
    try:
        await enqueue(str(job.id))
    except Exception as exc:
        if await document_service._mark_enqueue_failed(db, job, exc, document=document):
            raise api_error(503, "retry_queue_unavailable", "入队失败，请刷新任务列表后重试。") from exc
    return job
