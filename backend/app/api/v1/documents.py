import asyncio
import logging
import threading
import uuid
from pathlib import Path
from typing import Annotated, Protocol

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.api_errors import api_error
from app.db import get_db
from app.deps import get_current_user, require_kb_ai_consume, require_kb_permission
from app.models.document import Document, DocumentVersion
from app.models.knowledge_base import KnowledgeBase
from app.models.document_asset import DocumentAsset
from app.models.user import User
from app.models.chunk import Chunk
from app.observability.budget import (
    ModelPricingConfigurationError,
    UserBudgetExceededError,
    preflight_user_budget,
)
from app.observability.cost_context import (
    CostAttribution,
    reset_cost_attribution,
    set_cost_attribution,
)
from app.api.v1.retrieval_debug import (
    PROVIDER_RUN_FAILURES,
    _pricing_configuration_error,
    _provider_configuration_error,
    _provider_credential_error,
    _rollback_active_transaction,
    provider_failure_error,
)
from app.services.provider_connection_service import (
    ProviderConnectionConfigurationError,
    ProviderCredentialError,
)
from app.schemas.document import (
    CleaningPreviewBlockOut,
    CleaningPreviewOut,
    CleaningPreviewRequest,
    DocumentApplicabilityOut,
    DocumentApplicabilityUpdate,
    DocumentAssetOut,
    DocumentConflictOut,
    DocumentCorrectionOut,
    DocumentCorrectionRequest,
    DocumentOut,
    DocumentPublishOut,
    DocumentPublishRequest,
    DocumentRenameRequest,
    DocumentReviewOut,
    DocumentReviewRequest,
    DocumentVersionOut,
    IngestJobOut,
    ParsePreviewBlockOut,
    ParsePreviewOut,
    ParseRouteSummaryOut,
    QualityReportOut,
    ReparseRequest,
    TrialCandidateOut,
    TrialRetrievalOut,
    TrialRetrievalRequest,
)
from app.services import applicability_service, document_service
from app.services.audit_service import record_audit_log
from app.services.graph_job_service import GraphJobEnqueueError, create_and_enqueue_graph_job
from app.services.settings_service import get_effective_settings
from app.services.workspace_ai_policy import resolve_workspace_runtime_settings
from app.ingestion.cleaning import CleaningReport, preview_cleaning
from app.ingestion.loader import load_and_parse
from app.ingestion.processing_options import (
    InvalidProcessingOptions,
    merge_cleaning,
    resolve_cleaning,
)
from app.ingestion.redaction import redact_text_value
from app.services.redaction_policy import redaction_allowlist_for
from app.ingestion.upload_security import UnsafeUpload, scan_upload
from app.ingestion.antivirus import AntivirusUnavailable, MalwareDetected, scan_with_clamav
from app.retrieval.pipeline import retrieve

logger = logging.getLogger(__name__)

router = APIRouter()


async def _ensure_can_start_job(db: AsyncSession, user: User) -> None:
    # Callers have only loaded the document and checked access at this point;
    # job/version writes begin after the independent budget check succeeds.
    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.commit()
    try:
        await preflight_user_budget(db, user.id)
    except UserBudgetExceededError as exc:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            exc.code,
            "今日个人模型额度已用尽，暂不能启动新的处理任务。",
        ) from exc


async def _attach_current_version_numbers(
    documents: list[Document], db: AsyncSession
) -> list[Document]:
    await _attach_applicability(documents, db)
    version_ids = [item.current_version_id for item in documents if item.current_version_id]
    if not version_ids:
        return documents
    rows = (
        await db.execute(
            select(DocumentVersion.id, DocumentVersion.version_no).where(
                DocumentVersion.id.in_(version_ids)
            )
        )
    ).all()
    version_numbers = {version_id: version_no for version_id, version_no in rows}
    for document in documents:
        document.__dict__["current_version_no"] = version_numbers.get(
            document.current_version_id
        )
    return documents


async def _attach_applicability(documents: list[Document], db: AsyncSession) -> None:
    """Judge each document's business applicability today, including whether
    an applicable successor has replaced it (I-07)."""

    if not documents:
        return
    described = await applicability_service.describe_documents(db, documents)
    conflicts = await applicability_service.served_conflicts(db, documents)
    for document in documents:
        item = described[document.id]
        document.__dict__["applicability"] = DocumentApplicabilityOut(
            status=item.status,
            effective_from=item.effective_from,
            effective_until=item.effective_until,
            superseded_by_document_id=item.superseded_by_document_id,
            note=item.note,
            possible_conflicts=[
                DocumentConflictOut(document_id=other_id, filename=filename)
                for other_id, filename in conflicts.get(document.id, [])
            ],
        )


class AsyncReadable(Protocol):
    async def read(self, size: int = -1) -> bytes:
        ...


async def _read_limited_upload(file: AsyncReadable, *, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="File too large",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _validate_upload_filename(filename: str) -> None:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    allowed = {item.lower().lstrip(".") for item in settings.allowed_upload_extensions}
    if ext not in allowed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported file type",
        )


@router.post(
    "/knowledge-bases/{kb_id}/documents",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
)
async def upload_document(
    kb_id: uuid.UUID,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Document:
    await require_kb_permission(kb_id, user, db, levels=("write", "owner"))
    try:
        filename = document_service.sanitize_filename(file.filename or "")
    except document_service.InvalidFilename as exc:
        raise api_error(
            status.HTTP_400_BAD_REQUEST,
            "invalid_filename",
            "文件名无效。",
        ) from exc
    _validate_upload_filename(filename)
    data = await _read_limited_upload(file, max_bytes=settings.max_upload_bytes)
    try:
        scan = scan_upload(filename, file.content_type or "", data)
    except UnsafeUpload as exc:
        raise api_error(status.HTTP_400_BAD_REQUEST, exc.code, str(exc)) from exc
    scan_status = "clean"
    try:
        await scan_with_clamav(data)
    except MalwareDetected as exc:
        raise api_error(
            status.HTTP_400_BAD_REQUEST,
            "malware_detected",
            "文件未通过安全扫描。",
        ) from exc
    except AntivirusUnavailable:
        scan_status = "pending"
    await _ensure_can_start_job(db, user)
    kb = await db.get(KnowledgeBase, kb_id)
    if kb is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge base not found")
    try:
        document = await document_service.create_document_with_upload(
            db=db,
            kb_id=kb_id,
            filename=filename,
            mime_type=scan.mime_type,
            data=data,
            actor_id=user.id,
            workspace_id=kb.workspace_id,
            scan_status=scan_status,
            enqueue_job=scan_status == "clean",
        )
    except document_service.DocumentNameConflict as exc:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "document_filename_conflict",
            "知识库中已存在正在处理的同名文档，请稍后重试。",
        ) from exc
    except document_service.DocumentDuplicate as exc:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "document_duplicate",
            "知识库中已存在内容完全相同的文件。",
        ) from exc
    return (await _attach_current_version_numbers([document], db))[0]


@router.get("/knowledge-bases/{kb_id}/documents", response_model=list[DocumentOut])
async def list_documents(
    kb_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[Document]:
    await require_kb_permission(kb_id, user, db)
    rows = await db.scalars(
        select(Document)
        .where(Document.knowledge_base_id == kb_id)
        .order_by(Document.created_at.desc())
    )
    return await _attach_current_version_numbers(list(rows), db)


async def _get_document_checked(
    document_id: uuid.UUID, user: User, db: AsyncSession
) -> Document:
    document = await db.get(Document, document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    await require_kb_permission(document.knowledge_base_id, user, db)
    return document


@router.get("/documents/{document_id}", response_model=DocumentOut)
async def get_document(
    document_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Document:
    document = await _get_document_checked(document_id, user, db)
    return (await _attach_current_version_numbers([document], db))[0]


@router.patch("/documents/{document_id}", response_model=DocumentOut)
async def rename_document(
    document_id: uuid.UUID,
    payload: DocumentRenameRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Document:
    document = await db.get(Document, document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    await require_kb_permission(
        document.knowledge_base_id,
        user,
        db,
        levels=("write", "owner"),
    )
    try:
        renamed = await document_service.rename_document(
            db,
            document,
            filename=payload.filename,
            actor_id=user.id,
        )
    except document_service.DocumentNameConflict as exc:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "document_filename_conflict",
            "知识库中已存在同名文档。",
        ) from exc
    except document_service.InvalidFilename as exc:
        code = str(exc)
        message = (
            "重命名不能改变文件扩展名。"
            if code == "filename_extension_change_not_allowed"
            else "文件名无效。"
        )
        raise api_error(
            status.HTTP_400_BAD_REQUEST,
            code if code else "invalid_filename",
            message,
        ) from exc
    return (await _attach_current_version_numbers([renamed], db))[0]


_APPLICABILITY_ERROR_MESSAGES = {
    "invalid_effective_period": "生效日期不能晚于失效日期。",
    "supersedes_self": "文档不能替代自己。",
    "supersedes_not_in_knowledge_base": "被替代的文档必须在同一知识库中。",
    "supersedes_cycle": "替代关系不能形成循环。",
    "invalid_applicability_field": "不支持的适用期字段。",
}


@router.patch("/documents/{document_id}/applicability", response_model=DocumentOut)
async def update_document_applicability(
    document_id: uuid.UUID,
    payload: DocumentApplicabilityUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Document:
    """Owner-only: business applicability decides what readers are served,
    like publishing, so it is not a ``write`` capability."""

    document = await db.get(Document, document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    await require_kb_permission(document.knowledge_base_id, user, db, levels=("owner",))
    fields = {name: getattr(payload, name) for name in payload.model_fields_set}
    try:
        updated = await document_service.set_document_applicability(
            db, document, actor_id=user.id, fields=fields
        )
    except document_service.InvalidDocumentApplicability as exc:
        code = str(exc)
        raise api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            code,
            _APPLICABILITY_ERROR_MESSAGES.get(code, "适用期设置无效。"),
        ) from exc
    return (await _attach_current_version_numbers([updated], db))[0]


@router.get("/documents/{document_id}/versions", response_model=list[DocumentVersionOut])
async def list_versions(
    document_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[DocumentVersion]:
    await _get_document_checked(document_id, user, db)
    rows = await db.scalars(
        select(DocumentVersion)
        .where(DocumentVersion.document_id == document_id)
        .order_by(DocumentVersion.version_no.desc())
    )
    return list(rows)


@router.get(
    "/knowledge-bases/{kb_id}/document-review-queue",
    response_model=list[DocumentVersionOut],
)
async def document_review_queue(
    kb_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[DocumentVersion]:
    await require_kb_permission(kb_id, user, db)
    # Both owner decisions share one queue: quality/redaction review of a
    # candidate and business acceptance of an indexed version.
    rows = await db.scalars(
        select(DocumentVersion)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(
            Document.knowledge_base_id == kb_id,
            or_(
                DocumentVersion.review_status == "pending",
                DocumentVersion.publish_status == "pending",
            ),
        )
        .order_by(DocumentVersion.created_at.asc())
    )
    return list(rows)


@router.get(
    "/document-versions/{version_id}/quality-report",
    response_model=QualityReportOut,
)
async def quality_report(
    version_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> QualityReportOut:
    version = await db.get(DocumentVersion, version_id)
    if version is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document version not found")
    document = await db.get(Document, version.document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    await require_kb_permission(document.knowledge_base_id, user, db)
    metadata = version.parse_metadata if isinstance(version.parse_metadata, dict) else {}
    return QualityReportOut(
        version_id=version.id,
        document_id=version.document_id,
        quality_status=version.quality_status,
        review_status=version.review_status,
        index_status=version.index_status,
        redaction_status=version.redaction_status,
        quality_score=version.quality_score,
        report=dict(metadata.get("quality_report") or {}),
    )


@router.post(
    "/document-versions/{version_id}/review",
    response_model=DocumentReviewOut,
)
async def review_document_version(
    version_id: uuid.UUID,
    payload: DocumentReviewRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DocumentReviewOut:
    version = await db.get(DocumentVersion, version_id)
    if version is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document version not found")
    document = await db.get(Document, version.document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    await require_kb_permission(
        document.knowledge_base_id, user, db, levels=("owner",)
    )
    if (
        payload.decision == "approve"
        and version.review_idempotency_key != idempotency_key
    ):
        await _ensure_can_start_job(db, user)
    try:
        reviewed, job = await document_service.review_document_version(
            db,
            version,
            decision=payload.decision,
            reason=payload.reason,
            idempotency_key=idempotency_key,
            actor_id=user.id,
        )
    except document_service.InvalidDocumentReview as exc:
        raise api_error(
            status.HTTP_409_CONFLICT,
            str(exc),
            "该版本当前不能执行此复核决定。",
        ) from exc
    return DocumentReviewOut(
        version_id=reviewed.id,
        review_status=reviewed.review_status,
        index_status=reviewed.index_status,
        job_id=job.id if job is not None else None,
    )


@router.get("/document-versions/{version_id}/original")
async def download_original(
    version_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FileResponse:
    version = await db.get(DocumentVersion, version_id)
    if version is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document version not found")
    document = await db.get(Document, version.document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    await require_kb_permission(
        document.knowledge_base_id, user, db, levels=("owner",)
    )
    if version.scan_status != "clean":
        raise api_error(
            status.HTTP_409_CONFLICT,
            "original_not_scan_clean",
            "原件尚未通过安全扫描。",
        )
    try:
        source = Path(version.file_path).resolve(strict=True)
        source.relative_to(Path(settings.upload_dir).resolve())
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Original file not found") from exc
    await record_audit_log(
        db,
        actor_id=user.id,
        action="document.original_accessed",
        resource_type="document_version",
        resource_id=version.id,
        metadata={"document_id": str(document.id)},
        commit=True,
    )
    return FileResponse(
        source,
        media_type=document.mime_type or "application/octet-stream",
        filename=document.filename,
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/documents/{document_id}/reindex", response_model=IngestJobOut)
async def reindex(
    document_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    document = await db.get(Document, document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    # finding-06: 重建索引会 mint 新版本并在新版本上重新评估治理，可能自动索引。
    # 仅 owner 可触发，避免 write 用户重试直到绕过 review_required/被拒版本的审批门槛。
    await require_kb_permission(document.knowledge_base_id, user, db, levels=("owner",))
    await _ensure_can_start_job(db, user)
    return await document_service.reindex_document(db, document, actor_id=user.id)


@router.post("/documents/{document_id}/reparse", response_model=IngestJobOut)
async def reparse(
    document_id: uuid.UUID,
    payload: ReparseRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    document = await db.get(Document, document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    # finding-06: 重解析同样 mint 新版本并重新走 governance，可能绕过审批。
    # 仅 owner 可触发，与 reindex 对齐。
    await require_kb_permission(document.knowledge_base_id, user, db, levels=("owner",))
    await _ensure_can_start_job(db, user)
    try:
        return await document_service.reparse_document(
            db,
            document,
            parser_profile=payload.parser_profile,
            actor_id=user.id,
            chunk_max_tokens=payload.chunk_max_tokens,
            chunk_overlap_tokens=payload.chunk_overlap_tokens,
            remove_repeated_edges=payload.remove_repeated_edges,
            keep_hashes=payload.keep_hashes,
        )
    except InvalidProcessingOptions as exc:
        raise api_error(
            status.HTTP_400_BAD_REQUEST,
            str(exc),
            "分段或清洗参数超出允许范围。",
        ) from exc
    except ValueError as exc:
        # Do not echo internal ValueError text to the client: future code paths
        # may raise ValueError carrying SQL/parse internals. Log for diagnosis
        # and return a stable, user-safe message instead.
        logger.warning(
            "document reparse rejected for %s: %s",
            document_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无法重新解析该文档，请检查文档状态后重试。",
        ) from exc


@router.get("/documents/{document_id}/assets", response_model=list[DocumentAssetOut])
async def list_document_assets(
    document_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[DocumentAsset]:
    document = await _get_document_checked(document_id, user, db)
    rows = await db.scalars(
        select(DocumentAsset)
        .where(DocumentAsset.document_id == document.id)
        .order_by(DocumentAsset.created_at.asc())
    )
    return list(rows)


PREVIEW_PAGE_LIMIT_DEFAULT = 50
PREVIEW_PAGE_LIMIT_MAX = 200


def _preview_visible_to_non_owner(version: DocumentVersion) -> bool:
    """Current, review candidates and indexed-but-unpublished versions hold
    redacted content only; every other non-current version stays owner-only."""

    return bool(
        getattr(version, "is_current", False)
        or getattr(version, "index_status", None) == "candidate"
        or getattr(version, "publish_status", None) == "pending"
    )


def _cleaning_locations(cleaning: object) -> dict:
    """The persisted cleaning report minus anything a client should not need:
    it already holds hashes, counts and block locations only."""

    if not isinstance(cleaning, dict):
        return {}
    return {
        "policy_version": cleaning.get("policy_version"),
        "removed_repeated_blocks": int(cleaning.get("removed_repeated_blocks") or 0),
        "removed_pages": list(cleaning.get("removed_pages") or []),
        "protected_pages": list(cleaning.get("protected_pages") or []),
        "removed_blocks": list(cleaning.get("removed_blocks") or []),
        "kept_by_owner": list(cleaning.get("kept_by_owner") or []),
        "options": dict(cleaning.get("options") or {}),
    }


def _locate_structure_findings(structure: object, chunks: list[Chunk]) -> dict:
    """Attach the seq of the chunk that contains each finding's char span so a
    proofreader can open that page; findings and chunks share the chunker's
    normalized full-text offsets."""

    if not isinstance(structure, dict):
        return {}
    located: list[dict] = []
    for finding in structure.get("findings") or []:
        if not isinstance(finding, dict):
            continue
        item = dict(finding)
        raw_start = item.get("char_start")
        # 0 is a valid offset (a finding in the very first block).
        start = int(raw_start) if isinstance(raw_start, int) else -1
        item["chunk_seq"] = (
            next(
                (
                    chunk.seq
                    for chunk in chunks
                    if int(chunk.char_start or 0) <= start < int(chunk.char_end or 0)
                ),
                None,
            )
            if start >= 0
            else None
        )
        located.append(item)
    return {**structure, "findings": located}


CLEANING_PREVIEW_SNIPPET_CHARS = 200
_NATIVE_PDF_PROFILES = frozenset({"fast", "balanced", "high_accuracy"})
# Native re-parsing runs on a worker thread; a few concurrent previews are
# enough for owners and keep a burst from monopolising the API process.
_CLEANING_PREVIEW_SLOTS = threading.BoundedSemaphore(2)


def _cleaning_preview_profile(requested: str | None, version_profile: str | None) -> str:
    """Native profile the preview parses with: the requested one, else the
    version's own when it is native, else ``fast`` (auto/MinerU versions)."""

    if requested in _NATIVE_PDF_PROFILES:
        return str(requested)
    if version_profile in _NATIVE_PDF_PROFILES:
        return str(version_profile)
    return "fast"


@router.post(
    "/documents/{document_id}/cleaning-preview",
    response_model=CleaningPreviewOut,
)
async def cleaning_preview(
    document_id: uuid.UUID,
    payload: CleaningPreviewRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CleaningPreviewOut:
    """Show what the repeated page-edge rule removes now and would remove
    under the requested options, without persisting anything.

    Owner-only. The preview mirrors ``POST /documents/{id}/reparse``: it
    re-parses the file that re-parse would parse (the served version's file)
    natively — no remote parser, vision or embedding call — under the rules
    re-parse would inherit (the newest version's, with omitted fields kept),
    and returns redacted excerpts of the affected blocks so a rule change can
    be judged before a controlled re-parse mints a new candidate version.
    """
    document = await db.get(Document, document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    await require_kb_permission(document.knowledge_base_id, user, db, levels=("owner",))
    source, options_source = await document_service.resolve_reparse_sources(db, document)
    if source is None or options_source is None:
        raise api_error(
            status.HTTP_409_CONFLICT, "version_file_unavailable", "文档没有可用版本。"
        )
    if source.scan_status != "clean":
        raise api_error(
            status.HTTP_409_CONFLICT,
            "original_not_scan_clean",
            "原件尚未通过安全扫描。",
        )
    stored_options = (
        options_source.processing_options
        if isinstance(options_source.processing_options, dict)
        else {}
    )
    try:
        merged = merge_cleaning(
            stored_options.get("cleaning"), payload.remove_repeated_edges, payload.keep_hashes
        )
    except InvalidProcessingOptions as exc:
        raise api_error(status.HTTP_400_BAD_REQUEST, str(exc), "清洗参数无效。") from exc
    current_options = resolve_cleaning(stored_options)
    requested_options = (
        resolve_cleaning({"cleaning": merged}) if merged is not None else current_options
    )
    parser_profile = _cleaning_preview_profile(payload.parser_profile, source.parser_profile)
    allowlist = await redaction_allowlist_for(db, document.knowledge_base_id)
    try:
        data = await asyncio.to_thread(Path(source.file_path).read_bytes)
    except OSError as exc:
        raise api_error(
            status.HTTP_409_CONFLICT, "version_file_unavailable", "该版本的原文件不可读。"
        ) from exc

    def parse_and_preview() -> tuple[str, CleaningReport, CleaningReport]:
        with _CLEANING_PREVIEW_SLOTS:
            parsed = load_and_parse(
                document.filename,
                document.mime_type,
                data,
                parser_profile=parser_profile,
            )
            return (
                parsed.parser_name,
                preview_cleaning(parsed, current_options),
                preview_cleaning(parsed, requested_options),
            )

    try:
        parser_name, now, after = await asyncio.to_thread(parse_and_preview)
    except ValueError as exc:
        raise api_error(
            status.HTTP_409_CONFLICT, "cleaning_preview_unsupported", "该文件类型不支持清洗预览。"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - a damaged file must not surface as a 500
        logger.warning(
            "cleaning preview failed", extra={"version_id": str(source.id), "error": type(exc).__name__}
        )
        raise api_error(
            status.HTTP_409_CONFLICT, "cleaning_preview_failed", "该版本的原文件无法重新解析。"
        ) from exc
    removed_now = {block.hash for block in now.removed_blocks}
    removed_after = {block.hash for block in after.removed_blocks}
    blocks: list[CleaningPreviewBlockOut] = []
    seen: set[tuple[str, int]] = set()
    # Blocks the rule matched under either rule set, whether removed or kept:
    # a kept block must stay visible so the owner can revoke the keep.
    for block in [
        *now.removed_blocks,
        *now.exempt_blocks,
        *after.removed_blocks,
        *after.exempt_blocks,
    ]:
        key = (block.hash, block.block_index)
        if key in seen:
            continue
        seen.add(key)
        # Redact the whole block first so a number straddling the snippet
        # boundary cannot leak as a partial digit run.
        snippet = redact_text_value(block.text, allowlist)[0][:CLEANING_PREVIEW_SNIPPET_CHARS]
        blocks.append(
            CleaningPreviewBlockOut(
                hash=block.hash,
                page=block.page,
                block_index=block.block_index,
                heading_path=block.heading_path,
                chars=block.chars,
                snippet=snippet,
                removed_now=block.hash in removed_now,
                removed_after=block.hash in removed_after,
                kept_by_owner=block.hash in requested_options.keep_hashes,
            )
        )
    blocks.sort(key=lambda item: (item.page, item.block_index))
    parser_mismatch = (bool(source.parser_name) and source.parser_name != parser_name) or (
        bool(source.parser_profile) and source.parser_profile != parser_profile
    )
    await record_audit_log(
        db,
        actor_id=user.id,
        action="document.cleaning_preview",
        resource_type="document",
        resource_id=document.id,
        metadata={
            "version_id": str(source.id),
            "options_version_id": str(options_source.id),
            "requested_options": requested_options.as_options(),
            "parser_profile": parser_profile,
            "removed_now": len(now.removed_blocks),
            "removed_after": len(after.removed_blocks),
        },
        commit=True,
    )
    return CleaningPreviewOut(
        version_id=source.id,
        options_version_id=options_source.id,
        document_id=document.id,
        parser_name=parser_name,
        parser_profile=parser_profile,
        parser_mismatch=parser_mismatch,
        current_options=current_options.as_options(),
        requested_options=requested_options.as_options(),
        normalized_text_hash_now=now.normalized_text_hash,
        normalized_text_hash_after=after.normalized_text_hash,
        changed=now.normalized_text_hash != after.normalized_text_hash,
        removed_now=len(now.removed_blocks),
        removed_after=len(after.removed_blocks),
        blocks=blocks,
    )


@router.get("/documents/{document_id}/parse-preview", response_model=ParsePreviewOut)
async def parse_preview(
    document_id: uuid.UUID,
    chunk_id: Annotated[uuid.UUID | None, Query()] = None,
    version_id: Annotated[uuid.UUID | None, Query()] = None,
    offset: Annotated[int | None, Query(ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=PREVIEW_PAGE_LIMIT_MAX)] = PREVIEW_PAGE_LIMIT_DEFAULT,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ParsePreviewOut:
    """Page through every chunk of one version in seq order.

    ``chunk_id`` without ``offset`` opens the page that contains that chunk so a
    citation can be located inside the full document instead of a 50-chunk
    excerpt.
    """
    document = await _get_document_checked(document_id, user, db)
    version = None
    target_chunk = None
    if chunk_id is not None and version_id is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="chunk_id and version_id are mutually exclusive",
        )
    if version_id is not None:
        version = await db.get(DocumentVersion, version_id)
        if version is None or version.document_id != document.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Document version not found",
            )
    elif chunk_id is not None:
        target_chunk = await db.get(Chunk, chunk_id)
        if target_chunk is None or target_chunk.document_id != document.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Document chunk not found",
            )
        version = await db.get(DocumentVersion, target_chunk.document_version_id)
        if version is None or version.document_id != document.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Document version not found",
            )
    elif document.current_version_id is not None:
        version = await db.get(DocumentVersion, document.current_version_id)
        if version is not None and version.document_id != document.id:
            version = None
    if version is None and chunk_id is None:
        version = await db.scalar(
            select(DocumentVersion)
            .where(
                DocumentVersion.document_id == document.id,
                DocumentVersion.is_current.is_(True),
            )
            .order_by(DocumentVersion.version_no.desc())
        )
    if version is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document version not found")

    # finding-15 纵深防御：非 current / candidate / 待发布的旧版本（如被拒、failed、历史）
    # 中可能残留未脱敏中间态，仅 owner 可预览；read/write 用户只能看治理中的版本。
    if not _preview_visible_to_non_owner(version):
        await require_kb_permission(document.knowledge_base_id, user, db, levels=("owner",))

    chunks = list(
        await db.scalars(
            select(Chunk)
            .where(Chunk.document_version_id == version.id)
            .order_by(Chunk.seq.asc())
        )
    )
    assets = list(
        await db.scalars(
            select(DocumentAsset)
            .where(DocumentAsset.document_version_id == version.id)
            .order_by(DocumentAsset.created_at.asc())
        )
    )
    parsers = sorted(
        {item for item in [version.parser_name, *(chunk.parser_name for chunk in chunks)] if item}
    )
    page_offset = offset or 0
    if target_chunk is not None:
        target_index = next(
            (index for index, chunk in enumerate(chunks) if chunk.id == target_chunk.id), None
        )
        if target_index is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Document chunk not found",
            )
        if offset is None:
            page_offset = (target_index // limit) * limit
    preview_chunks = chunks[page_offset : page_offset + limit]

    parse_metadata = version.parse_metadata if isinstance(version.parse_metadata, dict) else {}
    processing_options = (
        version.processing_options if isinstance(version.processing_options, dict) else {}
    )
    route_metadata = {
        "requested_profile": parse_metadata.get("requested_profile", version.parser_profile or "fast"),
        "selected_engine": parse_metadata.get("selected_engine", version.parser_name or "native"),
        "quality_status": parse_metadata.get("quality_status", "passed"),
        "quality_score": parse_metadata.get("quality_score"),
        "route_reasons": parse_metadata.get("route_reasons", []),
        "complex_pages": parse_metadata.get("complex_pages", []),
        "critical_pages": parse_metadata.get("critical_pages", []),
        "fallback_engine": parse_metadata.get("fallback_engine"),
    }
    return ParsePreviewOut(
        document_id=document.id,
        document_version_id=version.id,
        parser_profile=version.parser_profile or "fast",
        parser_name=version.parser_name or "native",
        warnings=version.parse_warnings or [],
        page_count=version.page_count or 0,
        chunk_count=len(chunks),
        asset_count=len(assets),
        parsers=parsers,
        route=ParseRouteSummaryOut(**route_metadata),
        offset=page_offset,
        limit=limit,
        has_more=page_offset + len(preview_chunks) < len(chunks),
        version_no=version.version_no or 0,
        is_current=bool(getattr(version, "is_current", False)),
        index_status=version.index_status or "pending",
        review_status=version.review_status or "not_required",
        publish_status=getattr(version, "publish_status", None) or "not_required",
        processing_options=dict(processing_options),
        corrections=dict(parse_metadata.get("corrections") or {}),
        cleaning=_cleaning_locations(parse_metadata.get("cleaning")),
        structure=_locate_structure_findings(
            (parse_metadata.get("quality_report") or {}).get("structure"), chunks
        ),
        blocks=[
            ParsePreviewBlockOut(
                chunk_id=chunk.id,
                seq=chunk.seq,
                block_type=chunk.block_type or "text",
                asset_id=chunk.asset_id,
                heading_path=chunk.heading_path or "",
                page_from=chunk.page_from or 0,
                page_to=chunk.page_to or 0,
                parser_name=chunk.parser_name or "native",
                parse_confidence=chunk.parse_confidence or 1.0,
                source_ref=chunk.source_ref or "",
                snippet=chunk.content[:500],
                content=chunk.content,
                content_hash=chunk.content_hash or "",
                char_start=chunk.char_start or 0,
                char_end=chunk.char_end or 0,
                token_count=chunk.token_count or 0,
                bbox=chunk.bbox,
                corrected=bool(
                    isinstance(chunk.block_metadata, dict)
                    and (chunk.block_metadata.get("correction") or {}).get("applied")
                ),
            )
            for chunk in preview_chunks
        ],
    )


async def _get_version_checked(
    version_id: uuid.UUID, user: User, db: AsyncSession, *, levels: tuple[str, ...]
) -> tuple[DocumentVersion, Document]:
    version = await db.get(DocumentVersion, version_id)
    if version is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document version not found")
    document = await db.get(Document, version.document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    await require_kb_permission(document.knowledge_base_id, user, db, levels=levels)
    return version, document


@router.post(
    "/document-versions/{version_id}/publish",
    response_model=DocumentPublishOut,
)
async def publish_document_version(
    version_id: uuid.UUID,
    payload: DocumentPublishRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DocumentPublishOut:
    version, document = await _get_version_checked(version_id, user, db, levels=("owner",))
    try:
        published = await document_service.publish_document_version(
            db,
            version,
            decision=payload.decision,
            reason=payload.reason,
            idempotency_key=idempotency_key,
            actor_id=user.id,
        )
    except document_service.InvalidDocumentPublish as exc:
        raise api_error(
            status.HTTP_409_CONFLICT,
            str(exc),
            "该版本当前不能执行此发布决定。",
        ) from exc
    document = await db.get(Document, published.document_id) or document
    if published.publish_status == "published" and isinstance(db, AsyncSession):
        # Graph auto-build follows the promotion, exactly as the worker does
        # for auto-published versions. Failure to enqueue never undoes a publish.
        try:
            kb = await db.get(KnowledgeBase, document.knowledge_base_id)
            if kb is not None and kb.workspace_id is not None:
                runtime_settings, _ = await resolve_workspace_runtime_settings(
                    db, kb.workspace_id, await get_effective_settings(db)
                )
                if runtime_settings.get("graph_auto_build"):
                    await create_and_enqueue_graph_job(
                        db,
                        document.knowledge_base_id,
                        defer_seconds=settings.graph_auto_build_debounce_seconds,
                        initiating_user_id=user.id,
                        allow_user_budget_overdraft=True,
                    )
        except GraphJobEnqueueError as exc:
            logger.warning("auto graph build enqueue failed after publish: %s", exc.job.id)
        except Exception as exc:  # noqa: BLE001 - graph build is optional after publish
            logger.warning("auto graph build skipped after publish: %s", exc)
    return DocumentPublishOut(
        version_id=published.id,
        document_id=published.document_id,
        publish_status=published.publish_status,
        is_current=bool(published.is_current),
        document_status=document.status,
    )


@router.post(
    "/document-versions/{version_id}/trial-retrieval",
    response_model=TrialRetrievalOut,
)
async def trial_retrieval(
    version_id: uuid.UUID,
    payload: TrialRetrievalRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TrialRetrievalOut:
    """Owner-only sample retrieval against an indexed, unpublished version.

    The version replaces its document's current version for this call only;
    ordinary retrieval never sees it.
    """
    version, document = await _get_version_checked(version_id, user, db, levels=("owner",))
    if getattr(user, "is_demo", False):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "demo_capability_denied",
            "演示会话不支持此操作。",
        )
    # Trial retrieval spends embedding/rerank budget like retrieval debug does.
    await require_kb_ai_consume(document.knowledge_base_id, user, db)
    if version.index_status != "indexed" or version.publish_status != "pending":
        raise api_error(
            status.HTTP_409_CONFLICT,
            "version_not_trialable",
            "只有已索引、等待验收的版本可以试问。",
        )
    await _ensure_can_start_job(db, user)
    runtime_settings = None
    workspace_id = None
    if isinstance(db, AsyncSession):
        kb = await db.get(KnowledgeBase, document.knowledge_base_id)
        if kb is None or kb.workspace_id is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge base not found")
        workspace_id = kb.workspace_id
        try:
            runtime_settings, budget_state = await resolve_workspace_runtime_settings(
                db, kb.workspace_id, await get_effective_settings(db)
            )
        except ProviderConnectionConfigurationError as exc:
            await _rollback_active_transaction(db)
            raise _provider_configuration_error(exc) from exc
        except ProviderCredentialError as exc:
            await _rollback_active_transaction(db)
            raise _provider_credential_error(exc) from exc
        except ModelPricingConfigurationError as exc:
            await _rollback_active_transaction(db)
            raise _pricing_configuration_error(exc) from exc
        if budget_state["state"] in {"circuit_open", "fallback_unavailable"}:
            raise api_error(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "workspace_budget_circuit_open",
                "工作区模型预算当前不可用于试问检索。",
            )
        if db.in_transaction():
            await db.commit()
    attribution_token = None
    if workspace_id is not None:
        trial_key = f"trial-retrieval:{version.id}:{user.id}:{uuid.uuid4()}"
        attribution_token = set_cost_attribution(
            CostAttribution(
                workspace_id=workspace_id,
                user_id=user.id,
                request_id=trial_key,
                logical_request_key=trial_key,
            )
        )
    try:
        try:
            candidates = await retrieve(
                db,
                payload.query,
                [document.knowledge_base_id],
                top_k=payload.top_k,
                runtime_settings=runtime_settings,
                preview_version_ids=[version.id],
            )
        except ProviderConnectionConfigurationError as exc:
            await _rollback_active_transaction(db)
            raise _provider_configuration_error(exc) from exc
        except ProviderCredentialError as exc:
            await _rollback_active_transaction(db)
            raise _provider_credential_error(exc) from exc
        except ModelPricingConfigurationError as exc:
            await _rollback_active_transaction(db)
            raise _pricing_configuration_error(exc) from exc
        except PROVIDER_RUN_FAILURES as exc:
            await _rollback_active_transaction(db)
            raise provider_failure_error(exc, action="试问检索") from exc
    finally:
        if attribution_token is not None:
            reset_cost_attribution(attribution_token)
    await record_audit_log(
        db,
        actor_id=user.id,
        action="document.trial_retrieval",
        resource_type="document_version",
        resource_id=version.id,
        metadata={"document_id": str(document.id), "result_count": len(candidates)},
        commit=True,
    )
    results = [
        TrialCandidateOut(
            chunk_id=candidate.chunk_id,
            document_id=candidate.document_id,
            document_version_id=candidate.document_version_id,
            knowledge_base_id=candidate.knowledge_base_id,
            seq=candidate.seq,
            score=candidate.score,
            rerank_score=candidate.rerank_score,
            vector_score=candidate.vector_score,
            keyword_score=candidate.keyword_score,
            fusion_score=candidate.fusion_score,
            heading_path=candidate.heading_path,
            page_from=candidate.page_from,
            page_to=candidate.page_to,
            snippet=candidate.content[:500],
            block_type=candidate.block_type,
            asset_id=candidate.asset_id,
            source_ref=candidate.source_ref,
            parser_name=candidate.parser_name,
            parse_confidence=candidate.parse_confidence,
            bbox=candidate.bbox,
            neighbor_of=getattr(candidate, "neighbor_of", None),
            from_preview_version=candidate.document_version_id == version.id,
        )
        for candidate in candidates
    ]
    return TrialRetrievalOut(
        version_id=version.id,
        document_id=document.id,
        query=payload.query,
        candidates=results,
        # Neighbours ride along with a hit; they are not hits themselves.
        preview_hits=sum(
            1 for item in results if item.from_preview_version and item.neighbor_of is None
        ),
    )


@router.post("/documents/{document_id}/corrections", response_model=DocumentCorrectionOut)
async def correct_document(
    document_id: uuid.UUID,
    payload: DocumentCorrectionRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DocumentCorrectionOut:
    """Owner corrections become a derived version; the published text never
    changes in place."""
    document = await db.get(Document, document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    await require_kb_permission(document.knowledge_base_id, user, db, levels=("owner",))
    version = await db.get(DocumentVersion, payload.version_id)
    if version is None or version.document_id != document.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document version not found")
    await _ensure_can_start_job(db, user)
    try:
        next_version, job, corrected = await document_service.correct_document_version(
            db,
            document,
            version,
            items=[(item.chunk_id, item.content) for item in payload.items],
            reason=payload.reason,
            actor_id=user.id,
        )
    except document_service.InvalidDocumentCorrection as exc:
        raise api_error(
            status.HTTP_409_CONFLICT,
            str(exc),
            "该版本当前不能应用这些修正。",
        ) from exc
    return DocumentCorrectionOut(
        version_id=next_version.id,
        source_version_id=version.id,
        job_id=job.id,
        version_no=next_version.version_no,
        corrected_chunks=corrected,
    )


@router.delete("/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    document = await db.get(Document, document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    await require_kb_permission(document.knowledge_base_id, user, db, levels=("write", "owner"))
    file_paths = await document_service.delete_document_with_dependencies(
        db, document, actor_id=user.id
    )
    await db.commit()
    document_service.delete_uploaded_files(file_paths)
