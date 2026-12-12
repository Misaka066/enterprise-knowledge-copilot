"""文档服务:上传落盘、建版本、建任务、入队。"""
import hashlib
import os
import re
import shutil
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.chunk import Chunk
from app.models.conversation import Citation
from app.models.document import Document, DocumentFingerprint, DocumentVersion
from app.models.document_asset import DocumentAsset
from app.models.graph import EntityMention
from app.models.ingest_job import IngestJob
from app.models.knowledge_base import KnowledgeBase
from app.ingestion.processing_options import (
    MAX_CORRECTION_CHARS,
    MAX_CORRECTIONS_PER_VERSION,
    InvalidProcessingOptions,
    content_hash,
    merge_cleaning,
    merge_corrections,
    validate_chunking,
    validate_cleaning,
)
from app.ingestion.redaction import redact_text_value
from app.services.redaction_policy import redaction_allowlist_for
from app.services.settings_service import get_parser_profile
from app.services.audit_service import record_audit_log
from app.services.feedback_fix_link import on_fix_content_changed
from app.worker.queue import enqueue_ingest, enqueue_reindex, enqueue_reparse

_PORTABLE_ILLEGAL_FILENAME_RE = re.compile(r'[<>:"|?*]+')
_WHITESPACE_RE = re.compile(r"\s+")
_MAX_FILENAME_LENGTH = 180


class InvalidFilename(ValueError):
    pass


class DocumentNameConflict(ValueError):
    pass


class DocumentDuplicate(ValueError):
    pass


class InvalidDocumentReview(ValueError):
    pass


class InvalidDocumentPublish(ValueError):
    pass


class InvalidDocumentCorrection(ValueError):
    pass


class InvalidDocumentApplicability(ValueError):
    """str(exc) is the API error code."""


_APPLICABILITY_FIELDS = frozenset(
    {"effective_from", "effective_until", "supersedes_document_id", "applicability_note"}
)


async def set_document_applicability(
    db: AsyncSession,
    document: Document,
    *,
    actor_id: uuid.UUID,
    fields: dict,
) -> Document:
    """Owner decision about when the document's rule applies and what it
    replaces (I-07). Only the given fields change; the technical version and
    publish status are untouched. Replacement must stay inside the knowledge
    base and may not form a cycle, so a successor can never hide itself."""

    unknown = set(fields) - _APPLICABILITY_FIELDS
    if unknown:
        raise InvalidDocumentApplicability("invalid_applicability_field")
    current = (
        await db.get(Document, document.id, with_for_update=True, populate_existing=True)
        or document
    )
    effective_from = fields.get("effective_from", current.effective_from)
    effective_until = fields.get("effective_until", current.effective_until)
    if effective_from is not None and effective_until is not None and effective_from > effective_until:
        raise InvalidDocumentApplicability("invalid_effective_period")
    supersedes_id = fields.get("supersedes_document_id", current.supersedes_document_id)
    if supersedes_id is not None and supersedes_id != current.supersedes_document_id:
        if supersedes_id == current.id:
            raise InvalidDocumentApplicability("supersedes_self")
        # Two owners linking A->B and B->A at once would each pass the walk
        # below; serialise link changes per knowledge base first.
        await db.get(
            KnowledgeBase, current.knowledge_base_id, with_for_update=True, populate_existing=True
        )
        predecessor = await db.get(Document, supersedes_id)
        if predecessor is None or predecessor.knowledge_base_id != current.knowledge_base_id:
            raise InvalidDocumentApplicability("supersedes_not_in_knowledge_base")
        # Walk the chain the predecessor already has; reaching ourselves means
        # the new link would close a loop.
        seen = {current.id}
        cursor = predecessor
        while cursor.supersedes_document_id is not None:
            if cursor.supersedes_document_id in seen:
                raise InvalidDocumentApplicability("supersedes_cycle")
            seen.add(cursor.id)
            cursor = await db.get(
                Document, cursor.supersedes_document_id, populate_existing=True
            )
            if cursor is None:
                break
    note = fields.get("applicability_note", current.applicability_note or "")
    # Placeholders can be longer than what they replace: redact, then fit.
    note, _ = redact_text_value(str(note or "").strip())
    note = note[:200]

    before = {
        "effective_from": current.effective_from.isoformat() if current.effective_from else None,
        "effective_until": current.effective_until.isoformat() if current.effective_until else None,
        "supersedes_document_id": (
            str(current.supersedes_document_id) if current.supersedes_document_id else None
        ),
        "applicability_note": current.applicability_note or "",
    }
    previous_supersedes_id = current.supersedes_document_id
    serving_changed = (
        effective_from != current.effective_from
        or effective_until != current.effective_until
        or supersedes_id != current.supersedes_document_id
    )
    current.effective_from = effective_from
    current.effective_until = effective_until
    current.supersedes_document_id = supersedes_id
    current.applicability_note = note
    if serving_changed:
        # Whether this document is served changed, and so may whether the
        # document it replaces (before or after the change) is served.
        affected = [current.id] + [
            document_id
            for document_id in (previous_supersedes_id, supersedes_id)
            if document_id is not None
        ]
        await on_fix_content_changed(
            db, affected, reason="applicability_changed", actor_id=actor_id
        )
    after = {
        "effective_from": effective_from.isoformat() if effective_from else None,
        "effective_until": effective_until.isoformat() if effective_until else None,
        "supersedes_document_id": str(supersedes_id) if supersedes_id else None,
        "applicability_note": note,
    }
    await record_audit_log(
        db,
        actor_id=actor_id,
        action="document.applicability",
        resource_type="document",
        resource_id=current.id,
        metadata={"before": before, "after": after},
        commit=False,
    )
    if serving_changed and isinstance(db, AsyncSession):
        from app.services.evaluation_platform_service import record_evaluation_event
        await record_evaluation_event(db, current.knowledge_base_id, "knowledge", str(uuid.uuid4()))
    await db.commit()
    await db.refresh(current)
    return current


PUBLISH_POLICIES = ("auto", "review")


def sanitize_filename(filename: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(filename or ""))
    # NFKC folds full-width separators such as U+FF0F into '/', then the
    # basename step removes every caller-supplied directory segment.
    name = os.path.basename(normalized.replace("\\", "/")).strip()
    name = "".join(
        character
        for character in name
        if not unicodedata.category(character).startswith("C")
    )
    name = _PORTABLE_ILLEGAL_FILENAME_RE.sub("_", name)
    name = _WHITESPACE_RE.sub(" ", name).strip()
    stem_candidate = name.rsplit(".", 1)[0] if "." in name else name
    if not stem_candidate.strip(" ."):
        raise InvalidFilename("filename_stem_required")
    name = name.strip(" .")
    if not name:
        raise InvalidFilename("filename_required")

    suffix = Path(name).suffix
    stem = name[: -len(suffix)] if suffix else name
    if len(suffix) >= _MAX_FILENAME_LENGTH:
        raise InvalidFilename("filename_extension_too_long")
    if len(name) > _MAX_FILENAME_LENGTH:
        stem = stem[: _MAX_FILENAME_LENGTH - len(suffix)].rstrip(" .")
        if not stem:
            raise InvalidFilename("filename_stem_required")
        name = f"{stem}{suffix}"
    return name


def _is_under_directory(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def delete_uploaded_files(file_paths: list[str]) -> None:
    upload_root = Path(settings.upload_dir)
    for file_path in file_paths:
        path = Path(file_path)
        if not _is_under_directory(path, upload_root):
            continue
        if path.is_file():
            path.unlink()
        elif path.is_dir():
            # 版本的 MinerU artifact 目录({version_id}_mineru_artifacts)。
            shutil.rmtree(path, ignore_errors=True)


async def restore_cancelled_document(db: AsyncSession, job: IngestJob) -> None:
    """Reconcile the last active job under the parent lock, in the cancellation transaction."""
    if job.document_id is None:
        return
    document = await db.get(
        Document, job.document_id, with_for_update=True, populate_existing=True
    )
    if (
        document is None
        or document.current_version_id is not None
        or document.status not in {"pending", "parsing"}
    ):
        return
    active_job = await db.scalar(
        select(IngestJob.id).where(
            IngestJob.document_id == document.id,
            IngestJob.id != job.id,
            IngestJob.status.in_(("pending", "running", "cancel_requested")),
        ).limit(1)
    )
    if active_job is None:
        document.status = "failed"


async def _mark_enqueue_failed(
    db: AsyncSession,
    job: IngestJob,
    exc: Exception,
    *,
    document: Document | None = None,
) -> bool:
    """An enqueue error may be a lost acknowledgement, not a lost job."""
    if isinstance(db, AsyncSession):
        locked = await db.get(IngestJob, job.id, with_for_update=True, populate_existing=True)
        if (
            locked is None or locked.status != "pending" or locked.attempts
            or locked.started_at is not None
        ):
            # A worker, another dispatcher or cancellation already won.
            await db.commit()
            return False
        job = locked
        if document is not None:
            document = await db.get(
                Document, job.document_id, with_for_update=True, populate_existing=True
            )
    job.status = "failed"
    job.failure_kind = "enqueue_failed"
    job.retryable = False
    job.error = str(exc)[:2000]
    job.finished_at = datetime.now(timezone.utc)
    if document is not None:
        document.status = "failed" if document.current_version_id is None else "indexed"
    await db.commit()
    return True


async def create_document_with_upload(
    db: AsyncSession,
    kb_id: uuid.UUID,
    filename: str,
    mime_type: str,
    data: bytes,
    *,
    actor_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
    scan_status: str = "clean",
    enqueue_job: bool = True,
    _conflict_retry: bool = False,
) -> Document:
    """同名文件重传则在同一 document 下新增版本;否则新建 document。"""
    filename = sanitize_filename(filename)
    file_hash = hashlib.sha256(data).hexdigest()
    duplicate = await db.scalar(
        select(DocumentFingerprint).where(
            DocumentFingerprint.knowledge_base_id == kb_id,
            DocumentFingerprint.kind == "exact_file",
            DocumentFingerprint.fingerprint == file_hash,
        )
    )
    if duplicate is not None:
        raise DocumentDuplicate("document_duplicate")
    existing = await db.scalar(
        select(Document)
        .where(Document.knowledge_base_id == kb_id, Document.filename == filename)
        .with_for_update()
    )

    processing_options: dict = {}
    if existing is None:
        document = Document(
            knowledge_base_id=kb_id,
            filename=filename,
            mime_type=mime_type,
            status="pending",
        )
        db.add(document)
        try:
            await db.flush()  # 拿到 document.id
        except IntegrityError as exc:
            await db.rollback()
            if _conflict_retry:
                raise DocumentNameConflict("document_filename_conflict") from exc
            # A concurrent first upload created the missing row. Retry once so
            # this upload becomes the next immutable version under that row.
            return await create_document_with_upload(
                db,
                kb_id,
                filename,
                mime_type,
                data,
                actor_id=actor_id,
                workspace_id=workspace_id,
                scan_status=scan_status,
                enqueue_job=enqueue_job,
                _conflict_retry=True,
            )
        version_no = 1
    else:
        document = existing
        old_versions = await db.scalars(
            select(DocumentVersion).where(DocumentVersion.document_id == document.id)
        )
        max_no = 0
        for v in old_versions:
            max_no = max(max_no, v.version_no)
            if v.id == document.current_version_id:
                # Document-level chunking and cleaning rules follow the
                # document; corrections target the old file's text and are
                # not inherited.
                for key in ("chunking", "cleaning"):
                    value = (v.processing_options or {}).get(key)
                    if isinstance(value, dict):
                        processing_options[key] = dict(value)
        version_no = max_no + 1
        document.status = "indexed" if document.current_version_id is not None else "pending"

    storage_dir = (
        Path(settings.upload_dir)
        / str(workspace_id or "unscoped")
        / str(kb_id)
        / str(document.id)
    )
    storage_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(filename).suffix.lower()
    file_path = storage_dir / f"v{version_no}{suffix}"
    with file_path.open("wb") as f:
        f.write(data)

    version = DocumentVersion(
        document_id=document.id,
        version_no=version_no,
        file_path=str(file_path),
        file_hash=file_hash,
        size_bytes=len(data),
        is_current=False,
        parser_profile=await get_parser_profile(db),
        scan_status=scan_status,
        scanned_at=datetime.now(timezone.utc) if scan_status == "clean" else None,
        processing_options=processing_options,
    )
    db.add(version)
    try:
        await db.flush()
    except Exception:
        delete_uploaded_files([str(file_path)])
        await db.rollback()
        raise
    db.add(
        DocumentFingerprint(
            knowledge_base_id=kb_id,
            document_version_id=version.id,
            kind="exact_file",
            fingerprint=file_hash,
        )
    )

    job = IngestJob(
        id=uuid.uuid4(),
        document_id=document.id,
        document_version_id=version.id,
        type="ingest",
        status="pending",
        initiating_user_id=actor_id,
        allow_user_budget_overdraft=actor_id is not None,
    )
    db.add(job)
    if actor_id is not None:
        await record_audit_log(
            db,
            actor_id=actor_id,
            action="document.upload",
            resource_type="document",
            resource_id=document.id,
            metadata={
                "filename_hash": hashlib.sha256(filename.encode("utf-8")).hexdigest(),
                "version_id": str(version.id),
            },
            commit=False,
        )

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        delete_uploaded_files([str(file_path)])
        if "uq_document_fingerprints_kb_kind_value" in str(exc):
            raise DocumentDuplicate("document_duplicate") from exc
        raise DocumentNameConflict("document_filename_conflict") from exc
    await db.refresh(document)

    if enqueue_job:
        try:
            await enqueue_ingest(str(job.id))
        except Exception as exc:
            if await _mark_enqueue_failed(db, job, exc, document=document):
                raise
    return document


async def review_document_version(
    db: AsyncSession,
    version: DocumentVersion,
    *,
    decision: str,
    reason: str,
    idempotency_key: str,
    actor_id: uuid.UUID,
) -> tuple[DocumentVersion, IngestJob | None]:
    """Record one immutable owner decision and enqueue approved candidates."""

    reason = reason.strip()
    if decision not in {"approve", "reject"} or not reason or len(reason) > 1000:
        raise InvalidDocumentReview("invalid_review")
    if not idempotency_key.strip() or len(idempotency_key) > 200:
        raise InvalidDocumentReview("invalid_idempotency_key")
    reason, _ = redact_text_value(reason)

    # The endpoint already loaded this version into the identity map; without
    # populate_existing the row lock would guard a stale snapshot.
    locked = (
        await db.get(DocumentVersion, version.id, with_for_update=True, populate_existing=True)
        if isinstance(db, AsyncSession)
        else version
    ) or version
    if locked.review_idempotency_key == idempotency_key:
        existing_job = await db.scalar(
            select(IngestJob)
            .where(IngestJob.document_version_id == locked.id)
            .order_by(IngestJob.created_at.desc())
        )
        return locked, existing_job
    if locked.review_status != "pending":
        raise InvalidDocumentReview("review_decision_immutable")
    if (
        (
            locked.quality_status != "degraded"
            and locked.redaction_status != "review_required"
        )
        or locked.index_status != "candidate"
        or locked.redaction_status not in {"redacted", "not_needed", "review_required"}
        or locked.scan_status != "clean"
        or locked.duplicate_of_version_id is not None
        or locked.quality_status == "failed"
    ):
        raise InvalidDocumentReview("version_not_approvable")

    locked.review_status = "approved" if decision == "approve" else "rejected"
    locked.review_reason = reason
    locked.reviewed_by_id = actor_id
    locked.reviewed_at = datetime.now(timezone.utc)
    locked.review_idempotency_key = idempotency_key
    job: IngestJob | None = None
    if decision == "approve":
        job = IngestJob(
            id=uuid.uuid4(),
            document_id=locked.document_id,
            document_version_id=locked.id,
            type="ingest",
            status="pending",
            initiating_user_id=actor_id,
            allow_user_budget_overdraft=True,
        )
        db.add(job)
    else:
        locked.index_status = "skipped"

    await record_audit_log(
        db,
        actor_id=actor_id,
        action="document.reviewed",
        resource_type="document_version",
        resource_id=locked.id,
        metadata={"decision": decision, "reason_length": len(reason)},
        commit=False,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise InvalidDocumentReview("review_conflict") from exc
    if job is not None:
        try:
            await enqueue_ingest(str(job.id))
        except Exception as exc:
            if await _mark_enqueue_failed(db, job, exc):
                raise
    return locked, job


def supersede_older_pending_versions(
    document_id: uuid.UUID, *, version_no: int, exclude_id: uuid.UUID
):
    """Statement closing acceptance on versions a newer promotion overtook.

    Once a newer version serves users, an older version still awaiting
    acceptance can never be promoted (publishing it only records
    ``superseded``), so it leaves the review queue in the same transaction
    instead of waiting for an owner to discover that. Newer pending versions
    stay pending: they remain a real decision.
    """

    return (
        update(DocumentVersion)
        .where(
            DocumentVersion.document_id == document_id,
            DocumentVersion.id != exclude_id,
            DocumentVersion.publish_status == "pending",
            DocumentVersion.version_no < version_no,
        )
        .values(publish_status="superseded")
    )


async def publish_document_version(
    db: AsyncSession,
    version: DocumentVersion,
    *,
    decision: str,
    reason: str,
    idempotency_key: str,
    actor_id: uuid.UUID,
) -> DocumentVersion:
    """Record one immutable owner acceptance for an indexed, unpublished version.

    ``publish`` promotes the version atomically (demotion and promotion share
    one transaction); ``reject`` keeps the version indexed but never current.
    A version that a newer published version already overtook is marked
    ``superseded`` instead of rolling the document back.
    """

    reason = reason.strip()
    if decision not in {"publish", "reject"} or not reason or len(reason) > 1000:
        raise InvalidDocumentPublish("invalid_publish")
    if not idempotency_key.strip() or len(idempotency_key) > 200:
        raise InvalidDocumentPublish("invalid_idempotency_key")
    reason, _ = redact_text_value(reason)

    # Publishing can demote a sibling and supersede older candidates. Serialize
    # on the common parent before locking any version, including on rejection.
    # Both objects may already be cached from the endpoint's permission check.
    document = (
        await db.get(Document, version.document_id, with_for_update=True, populate_existing=True)
        if isinstance(db, AsyncSession)
        else await db.get(Document, version.document_id)
    )
    if document is None:
        raise InvalidDocumentPublish("document_not_found")
    locked = (
        await db.get(DocumentVersion, version.id, with_for_update=True, populate_existing=True)
        if isinstance(db, AsyncSession)
        else version
    )
    if locked is None or locked.document_id != document.id:
        raise InvalidDocumentPublish("version_not_publishable")
    if locked.publish_idempotency_key == idempotency_key:
        return locked
    if locked.publish_status != "pending":
        raise InvalidDocumentPublish("publish_decision_immutable")
    if (
        locked.index_status != "indexed"
        or locked.scan_status != "clean"
        or locked.quality_status == "failed"
        or locked.duplicate_of_version_id is not None
    ):
        raise InvalidDocumentPublish("version_not_publishable")
    now = datetime.now(timezone.utc)
    locked.publish_reason = reason
    locked.published_by_id = actor_id
    locked.publish_idempotency_key = idempotency_key
    if decision == "publish":
        current = (
            await db.get(DocumentVersion, document.current_version_id, populate_existing=True)
            if isinstance(db, AsyncSession) and document.current_version_id is not None
            else (
                await db.get(DocumentVersion, document.current_version_id)
                if document.current_version_id is not None
                else None
            )
        )
        if current is not None and current.version_no > locked.version_no:
            locked.publish_status = "superseded"
        else:
            await db.execute(
                update(DocumentVersion)
                .where(
                    DocumentVersion.document_id == document.id,
                    DocumentVersion.is_current.is_(True),
                )
                .values(is_current=False)
            )
            await db.execute(
                supersede_older_pending_versions(
                    document.id, version_no=locked.version_no, exclude_id=locked.id
                )
            )
            await db.flush()
            locked.is_current = True
            locked.publish_status = "published"
            locked.published_at = now
            first_publication = document.current_version_id is None
            document.current_version_id = locked.id
            if isinstance(db, AsyncSession):
                from app.services.evaluation_platform_service import record_evaluation_event
                await record_evaluation_event(db, document.knowledge_base_id, "knowledge", f"published:{locked.id}")
            document.status = "indexed"
            await on_fix_content_changed(db, document.id, reason="superseded", actor_id=actor_id)
            if first_publication and document.supersedes_document_id:
                await on_fix_content_changed(db, document.supersedes_document_id,
                                             reason="applicability_changed", actor_id=actor_id)
    else:
        locked.publish_status = "rejected"
        document.status = "indexed" if document.current_version_id is not None else "rejected"

    await record_audit_log(
        db,
        actor_id=actor_id,
        action="document.published" if locked.publish_status == "published" else "document.publish_reviewed",
        resource_type="document_version",
        resource_id=locked.id,
        metadata={
            "decision": decision,
            "publish_status": locked.publish_status,
            "reason_length": len(reason),
        },
        commit=False,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise InvalidDocumentPublish("publish_conflict") from exc
    return locked


async def correct_document_version(
    db: AsyncSession,
    document: Document,
    version: DocumentVersion,
    *,
    items: list[tuple[uuid.UUID, str]],
    reason: str,
    actor_id: uuid.UUID,
) -> tuple[DocumentVersion, IngestJob, int]:
    """Mint a derived version whose ingestion applies owner corrections.

    Chunks are addressed by the hash of the content the owner saw, so the
    correction survives re-parsing and is reported as unapplied when the parse
    no longer produces that text. Corrected text is redacted like any other
    owner-supplied text before it can reach chunk content.
    """

    reason = reason.strip()
    if not reason or len(reason) > 1000:
        raise InvalidDocumentCorrection("invalid_reason")
    if not items or len(items) > MAX_CORRECTIONS_PER_VERSION:
        raise InvalidDocumentCorrection("invalid_items")
    if version.document_id != document.id:
        raise InvalidDocumentCorrection("version_not_in_document")
    if version.index_status not in {"candidate", "indexed"} or version.scan_status != "clean":
        raise InvalidDocumentCorrection("version_not_correctable")
    chunk_ids = [chunk_id for chunk_id, _ in items]
    if len(set(chunk_ids)) != len(chunk_ids):
        raise InvalidDocumentCorrection("duplicate_chunk")
    chunks = {
        chunk.id: chunk
        for chunk in await db.scalars(
            select(Chunk).where(
                Chunk.document_version_id == version.id,
                Chunk.id.in_(chunk_ids),
            )
        )
    }
    new_items: list[dict] = []
    # Corrected text becomes chunk text: it keeps what the allowlist keeps.
    allowlist = await redaction_allowlist_for(db, document.knowledge_base_id)
    for chunk_id, content in items:
        chunk = chunks.get(chunk_id)
        if chunk is None:
            raise InvalidDocumentCorrection("chunk_not_in_version")
        cleaned = str(content or "").strip()
        if not cleaned or len(cleaned) > MAX_CORRECTION_CHARS:
            raise InvalidDocumentCorrection("invalid_content")
        redacted, _ = redact_text_value(cleaned, allowlist)
        if redacted == chunk.content:
            continue
        new_items.append(
            {
                "content_hash": chunk.content_hash or content_hash(chunk.content),
                "content": redacted,
                "seq": chunk.seq,
            }
        )
    if not new_items:
        raise InvalidDocumentCorrection("no_changes")
    reason, _ = redact_text_value(reason)

    document = (
        await db.get(Document, document.id, with_for_update=True, populate_existing=True)
        if isinstance(db, AsyncSession)
        else await db.get(Document, document.id, with_for_update=True)
    ) or document
    # Corrections accumulate along the document, not along the version the
    # owner happened to be reading: a fix submitted against an older preview
    # must not drop fixes that a newer (current or pending) version already
    # carries.
    newest = await _newest_version(db, document)
    try:
        merged = merge_corrections(
            version.processing_options,
            list(((getattr(newest, "processing_options", None) or {}).get("corrections") or []))
            + new_items,
        )
    except InvalidProcessingOptions as exc:
        raise InvalidDocumentCorrection(str(exc)) from exc
    newest_no = max(int(getattr(newest, "version_no", 0) or 0), version.version_no)
    next_version = DocumentVersion(
        id=uuid.uuid4(),
        document_id=document.id,
        version_no=newest_no + 1,
        file_path=version.file_path,
        file_hash=version.file_hash,
        size_bytes=version.size_bytes,
        page_count=version.page_count,
        is_current=False,
        parser_profile=version.parser_profile,
        parser_name=version.parser_name,
        parse_warnings=list(version.parse_warnings or []),
        parse_metadata=dict(version.parse_metadata or {}),
        scan_status=version.scan_status,
        scan_error=version.scan_error,
        scanned_at=version.scanned_at,
        processing_options={
            **_inheritable_options(version.processing_options),
            "corrections": merged,
            "derived_from_version_id": str(version.id),
        },
    )
    db.add(next_version)
    job = IngestJob(
        id=uuid.uuid4(),
        document_id=document.id,
        document_version_id=next_version.id,
        type="reindex",
        status="pending",
        initiating_user_id=actor_id,
        allow_user_budget_overdraft=True,
    )
    db.add(job)
    await record_audit_log(
        db,
        actor_id=actor_id,
        action="document.corrected",
        resource_type="document_version",
        resource_id=next_version.id,
        metadata={
            "document_id": str(document.id),
            "source_version_id": str(version.id),
            "corrected_chunks": len(new_items),
            "total_corrections": len(merged),
            "reason_length": len(reason),
        },
        commit=False,
    )
    await db.commit()
    await db.refresh(job)
    try:
        await enqueue_reindex(str(job.id))
    except Exception as exc:
        if await _mark_enqueue_failed(db, job, exc, document=document):
            raise
    return next_version, job, len(new_items)


async def rename_document(
    db: AsyncSession,
    document: Document,
    *,
    filename: str,
    actor_id: uuid.UUID,
) -> Document:
    normalized = sanitize_filename(filename)
    current = await db.get(Document, document.id, with_for_update=True) or document
    if Path(normalized).suffix.casefold() != Path(current.filename).suffix.casefold():
        raise InvalidFilename("filename_extension_change_not_allowed")
    if normalized == current.filename:
        return current

    conflict = await db.scalar(
        select(Document).where(
            Document.knowledge_base_id == current.knowledge_base_id,
            Document.filename == normalized,
            Document.id != current.id,
        )
    )
    if conflict is not None:
        raise DocumentNameConflict("document_filename_conflict")

    previous = current.filename
    current.filename = normalized
    await record_audit_log(
        db,
        actor_id=actor_id,
        action="document.rename",
        resource_type="document",
        resource_id=current.id,
        metadata={
            "old_filename_hash": hashlib.sha256(previous.encode("utf-8")).hexdigest(),
            "new_filename_hash": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
        },
        commit=False,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        # 并发重命名/上传赢得同名:唯一约束(uq_documents_kb_filename)兜底,
        # 上面的 check-then-commit 只是快速路径。
        await db.rollback()
        raise DocumentNameConflict("document_filename_conflict") from exc
    await db.refresh(current)
    return current


def _inheritable_options(options: dict | None) -> dict:
    """Processing options that follow the document into a derived version.

    ``derived_from_version_id`` names one specific lineage step and is set by
    the code that creates the derived version, never copied along.
    """
    cloned = dict(options or {})
    cloned.pop("derived_from_version_id", None)
    return cloned


async def _newest_version(db: AsyncSession, document: Document) -> DocumentVersion | None:
    """The document's highest-numbered version: it carries the accumulated
    corrections and chunking that every further derivation must keep."""
    return await db.scalar(
        select(DocumentVersion)
        .where(DocumentVersion.document_id == document.id)
        .order_by(DocumentVersion.version_no.desc())
        .limit(1)
    )


async def resolve_reparse_sources(
    db: AsyncSession, document: Document
) -> tuple[DocumentVersion | None, DocumentVersion | None]:
    """The two versions a re-parse derives from: the one whose file is parsed
    (the served version, or the only upload when nothing was ever served) and
    the one whose processing options are inherited (the newest version, which
    carries the accumulated corrections and rules). The cleaning preview uses
    the same pair so it predicts exactly what the re-parse will do."""

    source = await _retry_source_version(db, document)
    if source is None:
        return None, None
    newest = await _newest_version(db, document)
    return source, newest if newest is not None else source


async def _retry_source_version(
    db: AsyncSession, document: Document
) -> DocumentVersion | None:
    """Resolve source bytes for retry, including a failed first upload.

    A version only becomes current after ingestion succeeds.  When the first
    ingestion fails, the uploaded version is intentionally non-current but is
    still the only recoverable source for reparse/reindex.
    """
    if document.current_version_id is not None:
        version = await db.get(DocumentVersion, document.current_version_id)
        if version is not None:
            return version
    version = await db.scalar(
        select(DocumentVersion)
        .where(
            DocumentVersion.document_id == document.id,
            DocumentVersion.is_current.is_(True),
        )
        .order_by(DocumentVersion.version_no.desc())
    )
    if version is not None:
        return version
    return await db.scalar(
        select(DocumentVersion)
        .where(DocumentVersion.document_id == document.id)
        .order_by(DocumentVersion.version_no.desc())
    )


async def reindex_document(
    db: AsyncSession,
    document: Document,
    *,
    actor_id: uuid.UUID | None = None,
) -> IngestJob:
    document = await db.get(Document, document.id, with_for_update=True) or document
    current_version = await _retry_source_version(db, document)
    if current_version is None:
        raise RuntimeError("文档没有可用版本,无法重建索引")

    newest = await _newest_version(db, document)
    max_version_no = int(getattr(newest, "version_no", 0) or 0)
    # Options come from the newest version so a pending, corrected candidate
    # is not silently discarded by re-indexing the current file.
    options_source = newest if newest is not None else current_version
    next_version = DocumentVersion(
        id=uuid.uuid4(),
        document_id=document.id,
        version_no=max(max_version_no, current_version.version_no) + 1,
        file_path=current_version.file_path,
        file_hash=current_version.file_hash,
        size_bytes=current_version.size_bytes,
        page_count=current_version.page_count,
        is_current=False,
        parser_profile=current_version.parser_profile,
        parser_name=current_version.parser_name,
        parse_warnings=current_version.parse_warnings,
        parse_metadata=current_version.parse_metadata,
        scan_status=current_version.scan_status,
        scan_error=current_version.scan_error,
        scanned_at=current_version.scanned_at,
        processing_options=_inheritable_options(
            getattr(options_source, "processing_options", None)
        ),
    )
    db.add(next_version)
    job = IngestJob(
        id=uuid.uuid4(),
        document_id=document.id,
        document_version_id=next_version.id,
        type="reindex",
        status="pending",
        initiating_user_id=actor_id,
        allow_user_budget_overdraft=actor_id is not None,
    )
    db.add(job)
    if actor_id is not None:
        await record_audit_log(
            db,
            actor_id=actor_id,
            action="document.reindex",
            resource_type="document",
            resource_id=document.id,
            metadata={"version_id": str(next_version.id)},
            commit=False,
        )
    await db.commit()
    await db.refresh(job)
    try:
        await enqueue_reindex(str(job.id))
    except Exception as exc:
        if await _mark_enqueue_failed(db, job, exc, document=document):
            raise
    return job


async def reparse_document(
    db: AsyncSession,
    document: Document,
    *,
    parser_profile: str,
    actor_id: uuid.UUID | None = None,
    chunk_max_tokens: int | None = None,
    chunk_overlap_tokens: int | None = None,
    remove_repeated_edges: bool | None = None,
    keep_hashes: list[str] | None = None,
) -> IngestJob:
    if parser_profile not in {
        "auto",
        "fast",
        "balanced",
        "high_accuracy",
        "mineru_pipeline",
        "mineru_vlm",
    }:
        raise ValueError("unsupported parser profile")
    chunking = validate_chunking(chunk_max_tokens, chunk_overlap_tokens)
    # Validate before touching the document so a bad hash never takes the lock.
    validate_cleaning(remove_repeated_edges, keep_hashes)
    document = await db.get(Document, document.id, with_for_update=True) or document
    current_version, options_source = await resolve_reparse_sources(db, document)
    if current_version is None or options_source is None:
        raise RuntimeError("文档没有可用版本,无法重新解析")

    processing_options = _inheritable_options(
        getattr(options_source, "processing_options", None)
    )
    if chunking is not None:
        # A strategy change always mints a new candidate; it never rewrites the
        # published version in place.
        processing_options["chunking"] = chunking
    cleaning = merge_cleaning(
        processing_options.get("cleaning"), remove_repeated_edges, keep_hashes
    )
    if cleaning is not None:
        # Only the fields the owner sent change; the rest of the document's
        # cleaning rules (e.g. blocks kept earlier) carry over.
        processing_options["cleaning"] = cleaning
    max_version_no = int(getattr(options_source, "version_no", 0) or 0)
    next_version = DocumentVersion(
        id=uuid.uuid4(),
        document_id=document.id,
        version_no=max(max_version_no, current_version.version_no) + 1,
        file_path=current_version.file_path,
        file_hash=current_version.file_hash,
        size_bytes=current_version.size_bytes,
        page_count=0,
        is_current=False,
        parser_profile=parser_profile,
        parser_name="",
        parse_warnings=[],
        parse_metadata={},
        scan_status=current_version.scan_status,
        scan_error=current_version.scan_error,
        scanned_at=current_version.scanned_at,
        processing_options=processing_options,
    )
    db.add(next_version)
    job = IngestJob(
        id=uuid.uuid4(),
        document_id=document.id,
        document_version_id=next_version.id,
        type="reparse",
        status="pending",
        initiating_user_id=actor_id,
        allow_user_budget_overdraft=actor_id is not None,
    )
    db.add(job)
    if actor_id is not None:
        await record_audit_log(
            db,
            actor_id=actor_id,
            action="document.reparse",
            resource_type="document",
            resource_id=document.id,
            metadata={
                "version_id": str(next_version.id),
                "parser_profile": parser_profile,
                "chunking": chunking,
                "cleaning": cleaning,
            },
            commit=False,
        )
    await db.commit()
    await db.refresh(job)
    try:
        await enqueue_reparse(str(job.id))
    except Exception as exc:
        if await _mark_enqueue_failed(db, job, exc, document=document):
            raise
    return job


async def delete_document_with_dependencies(
    db: AsyncSession, document: Document, *, actor_id: uuid.UUID | None = None
) -> list[str]:
    # Match ingestion's attempt-lock order before touching chunks, versions
    # or feedback. A worker that lost its job cannot write the target version.
    await db.execute(delete(IngestJob).where(IngestJob.document_id == document.id))
    # Before the delete: the foreign key then clears the cases' link.
    await on_fix_content_changed(db, document.id, reason="deleted", actor_id=actor_id)
    versions = await db.scalars(
        select(DocumentVersion).where(DocumentVersion.document_id == document.id)
    )
    file_paths: list[str] = []
    for version in versions:
        if not isinstance(version, DocumentVersion) or not version.file_path:
            continue
        file_paths.append(version.file_path)
        # MinerU artifact 目录与版本文件同级,不随版本文件删除会泄漏磁盘。
        artifact_dir = Path(version.file_path).parent / f"{version.id}_mineru_artifacts"
        if artifact_dir.is_dir():
            file_paths.append(str(artifact_dir))

    chunk_ids = select(Chunk.id).where(Chunk.document_id == document.id)
    await db.execute(delete(EntityMention).where(EntityMention.chunk_id.in_(chunk_ids)))
    # Citation 有意不删:chunks.id 外键为 ON DELETE SET NULL(迁移 0020),
    # 引用靠 source 快照列在文档删除后继续展示,与 chunk 替换路径同一语义。
    await db.execute(
        update(Citation)
        .where(Citation.chunk_id.in_(chunk_ids))
        .values(chunk_id=None)
    )
    await db.execute(delete(Chunk).where(Chunk.document_id == document.id))
    await db.execute(delete(DocumentAsset).where(DocumentAsset.document_id == document.id))
    await db.execute(delete(DocumentVersion).where(DocumentVersion.document_id == document.id))
    await db.delete(document)
    if isinstance(db, AsyncSession):
        from app.services.evaluation_platform_service import record_evaluation_event
        await record_evaluation_event(db, document.knowledge_base_id, "knowledge", f"deleted:{document.id}")
    return file_paths
