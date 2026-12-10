"""摄入主链路:load -> parse -> chunk -> embed -> index。

由 app.worker.tasks 调用。pipeline 在开始时清空当前版本已有 chunk(幂等,
支持失败重试),再重新解析、切片、向量化并写库。

progress_cb 用于回写 ingest_jobs.progress(45->85 区间映射 embed 进度)。
"""
import asyncio
from collections.abc import Awaitable, Callable
import base64
import binascii
from dataclasses import dataclass, field
import hashlib
import json
import re
from pathlib import Path
import time
import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.ingestion.base import PermanentIngestionError, Block, ChunkDraft, ParsedDocument
from app.ingestion.cleaning import clean_parsed_document
from app.ingestion.chunker import chunk_document
from app.ingestion.contextualizer import (
    build_contextualized_content,
    build_contextualized_contents_with_llm,
    document_excerpt,
)
from app.ingestion.enrich import enrich_assets
from app.ingestion.loader import load_and_parse
from app.ingestion.mineru_client import (
    MineruClient,
    MineruError,
    MineruParseResult,
)
from app.ingestion.preflight import PdfPreflight, preflight_pdf
from app.services.redaction_policy import redaction_allowlist_for
from app.ingestion.processing_options import (
    ChunkingOptions,
    apply_corrections,
    cleaning_fingerprint,
    corrections_fingerprint,
    resolve_chunking,
    resolve_cleaning,
    resolve_corrections,
)
from app.ingestion.quality import POLICY_VERSION as QUALITY_POLICY_VERSION
from app.ingestion.quality import evaluate_parsed_document
from app.ingestion.redaction import POLICY_VERSION as REDACTION_POLICY_VERSION
from app.ingestion.redaction import (
    EMPTY_ALLOWLIST,
    RedactionAllowlist,
    redact_parsed_document,
    redact_text_value,
)
from app.models.chunk import Chunk
from app.models.document import Document, DocumentFingerprint, DocumentVersion
from app.models.document_asset import DocumentAsset
from app.observability.metrics import (
    observe_ingest_governance,
    observe_ingest_pii,
    observe_ingest_quality,
)
from app.providers.gateway import get_embedder
from app.providers.openai_compatible import is_volcengine_coding_embedding_url
from app.retrieval.segmentation import build_chunk_tsvector_expr, segment
from app.services.settings_service import get_effective_settings

ProgressCb = Callable[[int], Awaitable[None]]

_PIPELINE_METADATA_KEY = "_pipeline"
_CONTEXT_PIPELINE_VERSION = "context-v3-chunk-reuse"
_EMBEDDING_PIPELINE_VERSION = "embedding-v3-chunk-reuse"


@dataclass(frozen=True)
class IngestionPreparation:
    parsed: ParsedDocument
    runtime_settings: dict
    parser_profile: str


@dataclass(frozen=True)
class IngestionResult:
    outcome: str
    chunk_count: int

    @property
    def indexed(self) -> bool:
        return self.outcome == "indexed"


@dataclass(frozen=True)
class IngestionVersionState:
    version: DocumentVersion
    parsed: ParsedDocument
    runtime_settings: dict
    parser_profile: str


@dataclass(frozen=True)
class IngestionContextState:
    contextual_texts: list[str]
    context_fingerprint: str
    embedding_fingerprint: str
    previous_by_signature: dict[str, Chunk]
    lexical_aliases: list[list[str]] = field(default_factory=list)


def _image_needs_mineru_fallback(parsed: ParsedDocument, filename: str) -> bool:
    """Return true only when the native image path still has no useful text."""

    image_blocks = [
        block
        for block in parsed.blocks
        if block.block_type == "image" and (not block.asset_ref or block.asset_ref == filename)
    ]
    if not image_blocks:
        return False
    return any(
        block.confidence < 0.75
        or "等待 OCR" in block.text
        or "placeholder" in " ".join(parsed.warnings).lower()
        or block.parser_name == "native_image"
        for block in image_blocks
    )


def _image_has_extracted_text(parsed: ParsedDocument) -> bool:
    """True once vision, OCR or MinerU produced text for an uploaded image."""

    return any(
        (block.text or "").strip()
        and (
            bool((block.metadata or {}).get("enriched"))
            or not (block.parser_name or "").startswith("native_image")
        )
        for block in parsed.blocks
    )


def _trusted_service_path(file_ref: str) -> str | None:
    """服务返回的本地路径仅在解析后位于上传根目录内时可信(防任意路径注入)。"""
    try:
        resolved = Path(file_ref).resolve(strict=True)
        upload_root = Path(settings.upload_dir).resolve()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    try:
        resolved.relative_to(upload_root)
    except ValueError:
        return None
    return str(resolved)


def _materialize_mineru_payload(
    item: dict,
    *,
    artifact_root: Path,
    fallback_path: str,
) -> tuple[str, dict]:
    """Persist an inline service artifact without trusting its file name."""

    metadata = dict(item.get("metadata") or {})
    file_ref = str(item.get("file_ref") or "")
    encoded = item.get("content_base64")
    if not encoded:
        if file_ref:
            metadata.setdefault("service_file_ref", file_ref)
            trusted = _trusted_service_path(file_ref)
            if trusted is not None:
                return trusted, metadata
            metadata["artifact_ref_rejected"] = True
        return fallback_path, metadata
    try:
        raw = base64.b64decode(str(encoded), validate=True)
    except (binascii.Error, ValueError, TypeError):
        metadata["artifact_decode_failed"] = True
        return fallback_path, metadata
    artifact_root.mkdir(parents=True, exist_ok=True)
    safe_name = Path(file_ref).name or f"artifact-{uuid.uuid4().hex}.bin"
    target = artifact_root / f"{uuid.uuid4().hex}-{safe_name}"
    target.write_bytes(raw)
    metadata["sha256"] = str(item.get("sha256") or hashlib.sha256(raw).hexdigest())
    metadata["service_file_ref"] = file_ref
    return str(target), metadata


_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")


def _diagnostic_metadata(value):
    """Strip transferable binary payloads before diagnostics are stored in JSONB."""

    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            if key == "content_base64":
                output["content_base64_chars"] = len(str(item))
                continue
            if str(key).endswith("_sha256") and isinstance(item, str) and _HEX_DIGEST.fullmatch(item):
                # A digest is not personal data, and a digit run inside it must
                # not be mistaken for a phone number: the approval check reads it.
                output[key] = item
                continue
            output[key] = _diagnostic_metadata(item)
        return output
    if isinstance(value, list):
        return [_diagnostic_metadata(item) for item in value]
    if isinstance(value, str):
        return redact_text_value(value)[0]
    return value


@dataclass(frozen=True)
class IngestionEmbeddingState:
    vectors: list[list[float]]
    embedding_fingerprint: str


def _finalise_version_metadata(
    *,
    parsed: ParsedDocument,
    version: DocumentVersion,
    preflight: PdfPreflight | None,
    parser_profile: str,
    route_reasons: list[str],
    fallback_engine: str | None,
    parse_started: float,
    allowlist: RedactionAllowlist = EMPTY_ALLOWLIST,
) -> None:
    """finding-06 extraction: apply cleaning/redaction/quality and write the
    version's diagnostic metadata. Pure side-effect helper (no await)."""
    if parsed.page_count and version.page_count == 0:
        version.page_count = parsed.page_count
    version.parser_name = parsed.parser_name
    cleaning = clean_parsed_document(
        parsed, resolve_cleaning(getattr(version, "processing_options", None))
    )
    parsed.metadata["cleaning"] = cleaning.as_metadata()
    version.normalized_text_hash = cleaning.normalized_text_hash
    redaction = redact_parsed_document(parsed, allowlist)
    parsed.metadata["redaction"] = redaction.as_metadata()
    version.redaction_status = redaction.status
    quality = evaluate_parsed_document(
        parsed,
        expected_pages=preflight.page_count if preflight is not None else parsed.page_count,
        preflight=preflight,
    )
    version.quality_status = quality.status
    version.quality_score = quality.score
    observe_ingest_quality(quality.status)
    for entity_type, count in redaction.counts.items():
        observe_ingest_pii(entity_type, count)
    for warning in quality.warnings:
        if warning not in parsed.warnings:
            parsed.warnings.append(warning)
    for failure in quality.hard_failures:
        if failure not in parsed.warnings:
            parsed.warnings.append(failure)
    for advisory in quality.advisories:
        if advisory not in parsed.warnings:
            parsed.warnings.append(advisory)
    if quality.status != "passed":
        quality_warning = "quality_degraded" if quality.status == "degraded" else "quality_failed"
        if quality_warning not in parsed.warnings:
            parsed.warnings.append(quality_warning)
    quality_metadata = quality.as_metadata()
    parsed.metadata.update(quality_metadata)
    parsed.metadata["quality_report"] = {
        "policy_version": quality_metadata["policy_version"],
        "status": quality.status,
        "score": quality.score,
        "metrics": quality.metrics,
        "hard_failures": list(quality.hard_failures),
        "warnings": list(quality.warnings),
        "parser_name": parsed.parser_name,
        # Locatable structural findings (page/block/heading/char span), so a
        # reviewer can jump to the place instead of reading a total score.
        "structure": quality.structure.as_metadata(),
    }
    parsed.metadata.setdefault("requested_profile", parser_profile)
    parsed.metadata.setdefault("route_reasons", sorted(set(route_reasons)))
    parsed.metadata.setdefault("fallback_engine", fallback_engine)
    parsed.metadata.setdefault(
        "duration_ms", int((time.monotonic() - parse_started) * 1000)
    )
    if preflight is not None:
        parsed.metadata.update(
            {
                "requested_profile": parser_profile,
                "route_reasons": sorted(set(route_reasons)),
                "critical_pages": list(preflight.critical_pages),
                "complex_pages": list(preflight.complex_pages),
                "fallback_engine": fallback_engine,
                "preflight": {
                    "page_count": preflight.page_count,
                    "critical_pages": list(preflight.critical_pages),
                    "complex_pages": list(preflight.complex_pages),
                    "low_text_pages": [page.page for page in preflight.pages if page.low_text],
                },
                "duration_ms": int((time.monotonic() - parse_started) * 1000),
            }
        )
    version.parse_warnings = list(
        dict.fromkeys(redact_text_value(str(warning), allowlist)[0] for warning in parsed.warnings)
    )
    version.parse_metadata = _diagnostic_metadata(dict(parsed.metadata or {}))
    version.candidate_fingerprint = _candidate_fingerprint(
        version,
        parser_profile=parser_profile,
        parser_name=parsed.parser_name,
        normalized_text_hash=cleaning.normalized_text_hash,
        quality_policy=parsed.metadata.get("policy_version"),
        redaction_allowlist=redaction.allowlist_sha256,
    )


def _candidate_fingerprint(
    version: DocumentVersion,
    *,
    parser_profile: str | None,
    parser_name: str | None,
    normalized_text_hash: str | None,
    quality_policy: str | None,
    redaction_allowlist: str = "",
    redaction_policy: str = REDACTION_POLICY_VERSION,
) -> str:
    """Identity an approval binds to: source, parser, policies and corrections."""

    identity = {
        "file_hash": version.file_hash,
        "parser_profile": parser_profile,
        "parser_name": parser_name,
        "normalized_text_hash": normalized_text_hash,
        "quality_policy": quality_policy,
        "redaction_policy": redaction_policy,
    }
    if redaction_allowlist:
        # The allowlist changes chunk text without changing the normalized
        # source hash; an approval must not carry over across it.
        identity["redaction_allowlist"] = redaction_allowlist
    corrections = corrections_fingerprint(getattr(version, "processing_options", None))
    if corrections is not None:
        # Added only when present so candidates created before corrections
        # existed keep their recorded fingerprint and stay approvable.
        identity["corrections"] = corrections
    return _fingerprint(identity)


async def _try_mineru_image_fallback(
    *,
    parsed: ParsedDocument,
    data: bytes,
    document: Document,
    version: DocumentVersion,
    effective_settings: dict,
    route_reasons: list[str],
    progress_cb: ProgressCb | None,
) -> tuple[ParsedDocument, str | None]:
    """finding-06 extraction: attempt MinerU VLM fallback for image documents.

    Returns ``(parsed, fallback_engine)``. ``fallback_engine`` is set when the
    fallback was rejected and the native parse was kept.
    """
    fallback_engine: str | None = None
    try:
        image_result = await MineruClient(effective_settings).parse(
            data,
            filename=document.filename,
            mime_type=document.mime_type,
            mode="vlm",
            idempotency_key=f"{document.id}:{version.id}:{version.file_hash}:mineru_image",
            progress_cb=progress_cb,
        )
        image_quality = evaluate_parsed_document(image_result.parsed, expected_pages=1)
        native_quality = evaluate_parsed_document(parsed, expected_pages=1)
        if image_quality.status != "failed" and image_quality.score >= native_quality.score:
            parsed = image_result.parsed
            parsed.warnings.append("mineru_image_fallback")
            parsed.metadata.update(
                {
                    "selected_engine": image_result.engine,
                    "engine_version": image_result.engine_version,
                    "service_request_id": image_result.request_id,
                }
            )
            route_reasons.append("mineru_image_fallback")
        else:
            parsed.warnings.append("mineru_image_quality_failed")
            fallback_engine = "native_image"
            route_reasons.append("mineru_image_quality_failed")
    except MineruError as exc:
        parsed.warnings.extend([str(exc), "fallback_native_image"])
        fallback_engine = "native_image"
        route_reasons.extend([str(exc), "fallback_native_image"])
    return parsed, fallback_engine


async def _prepare_document(
    db: AsyncSession,
    document: Document,
    version: DocumentVersion,
    data: bytes,
    runtime_settings: dict | None,
    progress_cb: ProgressCb | None = None,
) -> IngestionPreparation:
    """Load, parse and enrich one version before chunking starts."""
    effective_settings = (
        runtime_settings
        if runtime_settings is not None
        else await get_effective_settings(db)
    )
    parser_profile = getattr(version, "parser_profile", None) or str(
        effective_settings.get("parser_profile", settings.parser_profile)
    )
    parse_started = time.monotonic()
    is_pdf = document.mime_type == "application/pdf" or document.filename.lower().endswith(".pdf")
    preflight: PdfPreflight | None = None
    mineru_result: MineruParseResult | None = None
    fallback_engine: str | None = None
    route_reasons: list[str] = []

    if is_pdf and parser_profile in {"auto", "mineru_pipeline", "mineru_vlm"}:
        preflight = preflight_pdf(data)
        parsed = preflight.parsed
        route_reasons.extend(preflight.route_reasons)
        selected_engine = (
            preflight.route
            if parser_profile == "auto"
            else ("mineru_vlm" if parser_profile == "mineru_vlm" else "mineru_pipeline")
        )
        if selected_engine != "native_pdf":
            try:
                mineru_result = await MineruClient(effective_settings).parse(
                    data,
                    filename=document.filename,
                    mode="vlm" if selected_engine == "mineru_vlm" else "pipeline",
                    idempotency_key=f"{document.id}:{version.id}:{version.file_hash}:{selected_engine}",
                    progress_cb=progress_cb,
                )
                candidate_quality = evaluate_parsed_document(
                    mineru_result.parsed,
                    expected_pages=preflight.page_count,
                    preflight=preflight,
                )
                native_quality = evaluate_parsed_document(
                    preflight.parsed,
                    expected_pages=preflight.page_count,
                    preflight=preflight,
                )
                if candidate_quality.status == "failed":
                    if "mineru_quality_failed" not in mineru_result.parsed.warnings:
                        mineru_result.parsed.warnings.append("mineru_quality_failed")
                    route_reasons.append("mineru_quality_failed")
                if candidate_quality.status == "failed" and native_quality.score > candidate_quality.score:
                    parsed = preflight.parsed
                    fallback_engine = "native_pdf"
                    parsed.warnings.append("mineru_quality_failed")
                    parsed.warnings.append("fallback_native_pdf")
                    route_reasons.extend(["mineru_quality_failed", "fallback_native_pdf"])
                else:
                    parsed = mineru_result.parsed
                if parsed is mineru_result.parsed:
                    parsed.parser_name = mineru_result.engine
                    service_fallback = parsed.metadata.get("mineru_fallback_engine")
                    if service_fallback:
                        fallback_engine = str(service_fallback)
                        route_reasons.append(str(service_fallback))
                    # 仅在质量比较后确实采用 MinerU 时记录;回退 native 时同时出现
                    # mineru_selected 与 fallback_native_pdf 会误导排查。
                    route_reasons.append("mineru_selected")
                parsed.metadata.update(
                    {
                        "selected_engine": parsed.parser_name,
                        "engine_version": mineru_result.engine_version if parsed is mineru_result.parsed else "native",
                        "service_request_id": mineru_result.request_id,
                    }
                )
            except MineruError as exc:
                fallback_engine = "native_pdf"
                parsed = preflight.parsed
                parsed.warnings.append(str(exc))
                parsed.warnings.append("fallback_native_pdf")
                parsed.metadata.update(
                    {"selected_engine": "native_pdf", "fallback_engine": selected_engine}
                )
                route_reasons.append(str(exc))
                route_reasons.append("fallback_native_pdf")
        else:
            parsed.metadata.update({"selected_engine": "native_pdf"})
    else:
        parsed = load_and_parse(
            document.filename,
            document.mime_type,
            data,
            parser_profile=parser_profile,
        )
        parsed.metadata.setdefault("selected_engine", parsed.parser_name)

    if bool(
        effective_settings.get(
            "raw_document_trusted_boundary",
            settings.raw_document_trusted_boundary,
        )
    ):
        await enrich_assets(
            parsed,
            data=data,
            filename=document.filename,
            mime_type=document.mime_type,
            runtime_settings=effective_settings,
        )
    elif bool(
        effective_settings.get("enable_vision_fallback", settings.enable_vision_fallback)
    ):
        parsed.warnings.append("raw_document_remote_enrichment_blocked")
    is_image = document.mime_type.startswith("image/") or document.filename.lower().endswith(
        (".png", ".jpg", ".jpeg", ".webp")
    )
    if (
        not is_pdf
        and is_image
        and bool(effective_settings.get("mineru_enabled", settings.mineru_enabled))
        and _image_needs_mineru_fallback(parsed, document.filename)
    ):
        parsed, image_fallback = await _try_mineru_image_fallback(
            parsed=parsed,
            data=data,
            document=document,
            version=version,
            effective_settings=effective_settings,
            route_reasons=route_reasons,
            progress_cb=progress_cb,
        )
        if image_fallback is not None:
            fallback_engine = image_fallback
    if not is_pdf and is_image and not _image_has_extracted_text(parsed):
        # Indexing "an image, awaiting OCR" would put a sentence in the index
        # that matches every image question and answers none (Q-04).
        raise PermanentIngestionError(
            "vision_required",
            "图片没有可用的 OCR 或视觉结果，未建立索引。请管理员启用视觉增强后重新解析，"
            "或上传包含文字的文档。",
        )
    # finding-06 extraction: governance + metadata finalisation lives in its
    # own helper so _prepare_document reads as "parse → enrich → fallback →
    # finalise" instead of as 80 lines of warning/metadata bookkeeping.
    allowlist = await redaction_allowlist_for(
        db, document.knowledge_base_id, runtime_settings=effective_settings
    )
    _finalise_version_metadata(
        parsed=parsed,
        version=version,
        allowlist=allowlist,
        preflight=preflight,
        parser_profile=parser_profile,
        route_reasons=route_reasons,
        fallback_engine=fallback_engine,
        parse_started=parse_started,
    )
    return IngestionPreparation(parsed, effective_settings, parser_profile)


def _corrected_context_source(parsed: ParsedDocument, drafts: list[ChunkDraft]) -> ParsedDocument:
    """A block view of the corrected drafts for excerpt/context building.

    Shares the warnings list with ``parsed`` so contextualizer warnings still
    reach the version; assets and parser identity stay on the real parse.
    """
    return ParsedDocument(
        blocks=[
            Block(
                text=draft.content,
                heading_path=[part.strip() for part in draft.heading_path.split(">") if part.strip()],
                page=draft.page_from,
                block_type=draft.block_type,
                parser_name=draft.parser_name,
                source_ref=draft.source_ref,
            )
            for draft in drafts
        ],
        page_count=parsed.page_count,
        parser_name=parsed.parser_name,
        warnings=parsed.warnings,
        metadata=parsed.metadata,
    )


def _draft_chunks(parsed: ParsedDocument, *, chunking: ChunkingOptions) -> list[ChunkDraft]:
    """Create and validate chunk drafts as an explicit pipeline stage."""
    drafts = chunk_document(
        parsed,
        max_tokens=chunking.max_tokens,
        overlap_tokens=chunking.overlap_tokens,
    )
    if not drafts:
        raise RuntimeError("empty chunk result, please check parse quality")
    seen_spans: set[tuple[int, int, str]] = set()
    for draft in drafts:
        signature = (draft.char_start, draft.char_end, draft.content)
        if signature in seen_spans:
            raise RuntimeError("duplicate chunk result, please check parser or chunking rules")
        seen_spans.add(signature)
    return drafts


def _fingerprint(values: dict) -> str:
    payload = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _draft_signature(draft: ChunkDraft, *, occurrence: int) -> str:
    return _fingerprint(
        {
            "content": draft.content,
            "heading_path": draft.heading_path,
            "page_from": draft.page_from,
            "page_to": draft.page_to,
            "block_type": draft.block_type,
            "source_ref": draft.source_ref,
            "occurrence": occurrence,
        }
    )


def _draft_signatures(drafts: list[ChunkDraft]) -> list[str]:
    occurrences: dict[str, int] = {}
    signatures: list[str] = []
    for draft in drafts:
        identity = _fingerprint(
            {
                "content": draft.content,
                "heading_path": draft.heading_path,
                "page_from": draft.page_from,
                "page_to": draft.page_to,
                "block_type": draft.block_type,
                "source_ref": draft.source_ref,
            }
        )
        occurrence = occurrences.get(identity, 0)
        occurrences[identity] = occurrence + 1
        signatures.append(_draft_signature(draft, occurrence=occurrence))
    return signatures


def _pipeline_fingerprints(
    *,
    version: DocumentVersion,
    parsed: ParsedDocument,
    filename: str,
    parser_profile: str,
    runtime_settings: dict,
    chunking: ChunkingOptions | None = None,
) -> tuple[str, str, str, str]:
    if chunking is None:
        chunking = resolve_chunking(None)
    file_fingerprint = _fingerprint(
        {
            "version": "file-v1",
            "file_hash": version.file_hash or "",
        }
    )
    parser_inputs = {
        "version": "parser-v2-chunk-reuse",
        "parser_profile": parser_profile,
        "parser_name": parsed.parser_name,
        "chunk_max_tokens": chunking.max_tokens,
        "chunk_overlap_tokens": chunking.overlap_tokens,
    }
    # Default cleaning keeps the legacy fingerprint so existing chunks stay
    # reusable; any owner-adjusted rule changes the parse identity.
    cleaning = cleaning_fingerprint(getattr(version, "processing_options", None))
    if cleaning is not None:
        parser_inputs["cleaning"] = cleaning
    parser_fingerprint = _fingerprint(parser_inputs)
    contextualizer_enabled = bool(
        runtime_settings.get("enable_llm_contextualizer", settings.enable_llm_contextualizer)
    )
    embedding_context_mode = str(
        runtime_settings.get("embedding_context_mode") or settings.embedding_context_mode
    )
    include_excerpt = embedding_context_mode != "clean_heading"
    context_inputs = {
        "version": _CONTEXT_PIPELINE_VERSION,
        "parser": parser_fingerprint,
        "filename": filename,
        "mode": "llm" if contextualizer_enabled else "deterministic",
    }
    if include_excerpt:
        context_inputs["document_excerpt"] = document_excerpt(
            parsed, max_chars=800 if contextualizer_enabled else 320
        )
    else:
        context_inputs["embedding_context_mode"] = "clean_heading"
        if contextualizer_enabled:
            context_inputs["document_excerpt"] = document_excerpt(parsed, max_chars=800)
    if contextualizer_enabled:
        context_inputs.update(
            {
                "provider_connection_id": runtime_settings.get("llm_connection_id"),
                "provider": runtime_settings.get("llm_provider"),
                "model": runtime_settings.get("llm_model"),
            }
        )
    context_fingerprint = _fingerprint(context_inputs)
    embedding_fingerprint = _fingerprint(
        {
            "version": _EMBEDDING_PIPELINE_VERSION,
            "context": context_fingerprint,
            "provider_connection_id": runtime_settings.get("embedding_connection_id"),
            "provider": runtime_settings.get("embedding_provider"),
            "model": runtime_settings.get("embedding_model"),
            "dim": runtime_settings.get("embedding_dim", settings.embedding_dim),
            "base_url": runtime_settings.get("embedding_base_url", ""),
        }
    )
    return (
        file_fingerprint,
        parser_fingerprint,
        context_fingerprint,
        embedding_fingerprint,
    )


def _reuse_source_version_id(
    document: Document, target_version: DocumentVersion
) -> uuid.UUID | None:
    """Version whose chunks may be reused: the one a correction derived from,
    else the current version. Reuse stays fingerprint-guarded either way."""
    options = getattr(target_version, "processing_options", None)
    derived = (options or {}).get("derived_from_version_id") if isinstance(options, dict) else None
    if derived:
        try:
            derived_id = uuid.UUID(str(derived))
        except ValueError:
            derived_id = None
        if derived_id is not None and derived_id != target_version.id:
            return derived_id
    source_version_id = document.current_version_id
    if source_version_id is None or source_version_id == target_version.id:
        return None
    return source_version_id


async def _load_previous_chunks(
    db: AsyncSession, document: Document, target_version: DocumentVersion
) -> list[Chunk]:
    source_version_id = _reuse_source_version_id(document, target_version)
    if source_version_id is None:
        return []
    scalars = getattr(db, "scalars", None)
    if scalars is None:
        return []
    return list(
        await scalars(
            select(Chunk)
            .where(
                Chunk.document_id == document.id,
                Chunk.document_version_id == source_version_id,
            )
            .order_by(Chunk.seq)
        )
    )


async def _load_previous_version(
    db: AsyncSession, document: Document, target_version: DocumentVersion
) -> DocumentVersion | None:
    """Load the source version used for chunk reuse before Provider work."""
    source_version_id = _reuse_source_version_id(document, target_version)
    if source_version_id is None:
        return None
    getter = getattr(db, "get", None)
    if getter is None:
        return None
    return await getter(DocumentVersion, source_version_id)


def _should_force_full_reembed(
    source_version: DocumentVersion | None,
    target_version: DocumentVersion,
) -> bool:
    """Invalidate all vectors only for a byte change with stable/unknown normalized text."""
    target_hash = target_version.normalized_text_hash
    if source_version is None or not target_hash:
        return False
    if source_version.file_hash == target_version.file_hash:
        return False
    source_hash = source_version.normalized_text_hash
    return not source_hash or source_hash == target_hash


def _validate_parsed_document(parsed) -> None:
    if not parsed.blocks:
        raise RuntimeError("empty parsed document, please check source content")


async def _resolve_version(
    db: AsyncSession,
    document: Document,
    version_id: uuid.UUID | None = None,
) -> DocumentVersion | None:
    if version_id is not None:
        version = await db.get(DocumentVersion, version_id)
        if version is not None and version.document_id == document.id:
            return version
        return None
    if document.current_version_id is not None:
        version = await db.get(DocumentVersion, document.current_version_id)
        if version is not None:
            return version
    return await db.scalar(
        select(DocumentVersion)
        .where(
            DocumentVersion.document_id == document.id,
            DocumentVersion.is_current.is_(True),
        )
        .order_by(DocumentVersion.version_no.desc())
    )


async def _resolve_stage(
    db: AsyncSession, document: Document, version_id: uuid.UUID | None
) -> DocumentVersion:
    """Stage 1: resolve the target version before provider work starts."""
    version = await _resolve_version(db, document, version_id)
    if version is None:
        raise RuntimeError("文档没有可用版本,无法摄入")
    return version


async def _register_normalized_fingerprint(
    db: AsyncSession,
    document: Document,
    version: DocumentVersion,
    *,
    before_write: Callable[[], Awaitable[None]] | None = None,
) -> uuid.UUID | None:
    """Claim normalized content without treating a document's own history as duplicate."""

    if not isinstance(db, AsyncSession) or not version.normalized_text_hash:
        return None
    if before_write is not None:
        await before_write()
    # Rollback expires ORM state on a real AsyncSession. Keep every value used
    # by the conflict/retry path as a primitive so no implicit lazy load can
    # occur after the rollback.
    document_id = document.id
    knowledge_base_id = document.knowledge_base_id
    version_id = version.id
    normalized_text_hash = version.normalized_text_hash

    fingerprint_filters = (
        DocumentFingerprint.knowledge_base_id == knowledge_base_id,
        DocumentFingerprint.kind == "normalized_text",
        DocumentFingerprint.fingerprint == normalized_text_hash,
    )
    same_document = await db.scalar(
        select(DocumentFingerprint)
        .join(DocumentVersion, DocumentVersion.id == DocumentFingerprint.document_version_id)
        .where(
            *fingerprint_filters,
            DocumentVersion.document_id == document_id,
        )
    )
    if same_document is not None:
        same_document.document_version_id = version_id
        await db.flush()
        await db.commit()
        return None

    cross_document = await db.scalar(
        select(DocumentFingerprint).where(
            *fingerprint_filters,
            DocumentFingerprint.document_version_id.in_(
                select(DocumentVersion.id).where(
                    DocumentVersion.document_id != document_id,
                )
            ),
        )
    )
    if cross_document is not None:
        winner_id = cross_document.document_version_id
        await db.commit()
        return winner_id

    for attempt in range(2):
        db.add(
            DocumentFingerprint(
                knowledge_base_id=knowledge_base_id,
                document_version_id=version_id,
                kind="normalized_text",
                fingerprint=normalized_text_hash,
            )
        )
        try:
            await db.flush()
            # The claim must be durable before any provider call so the write
            # lock never spans contextualization or embedding. Accepted tradeoff:
            # a later hard provider failure leaves the claim in place, matching
            # the existing rejected/review-required fingerprint semantics.
            await db.commit()
            return None
        except IntegrityError:
            await db.rollback()
            if before_write is not None:
                await before_write()
            winner_same_document = await db.scalar(
                select(DocumentFingerprint)
                .join(DocumentVersion, DocumentVersion.id == DocumentFingerprint.document_version_id)
                .where(
                    *fingerprint_filters,
                    DocumentVersion.document_id == document_id,
                )
            )
            if winner_same_document is not None:
                # Another version of this document won the claim. Keep its
                # ownership and let this version continue through normal indexing.
                await db.commit()
                return None
            winner_cross_document = await db.scalar(
                select(DocumentFingerprint)
                .join(DocumentVersion, DocumentVersion.id == DocumentFingerprint.document_version_id)
                .where(
                    *fingerprint_filters,
                    DocumentVersion.document_id != document_id,
                )
            )
            if winner_cross_document is not None:
                winner_id = winner_cross_document.document_version_id
                await db.commit()
                return winner_id
            if attempt == 1:
                # A winner may have rolled back between the failed insert and
                # both reads. Do not fail the job or invent a duplicate result.
                await db.commit()
                return None
    return None


async def _load_parse_normalize_stage(
    db: AsyncSession,
    document: Document,
    version: DocumentVersion,
    runtime_settings: dict | None,
    progress_cb: ProgressCb | None = None,
) -> IngestionVersionState:
    """Stages 2–4: load, parse, validate, normalize and enrich metadata."""
    data = await asyncio.to_thread(Path(version.file_path).read_bytes)
    preparation = await _prepare_document(
        db, document, version, data, runtime_settings, progress_cb=progress_cb
    )
    return IngestionVersionState(
        version=version,
        parsed=preparation.parsed,
        runtime_settings=preparation.runtime_settings,
        parser_profile=preparation.parser_profile,
    )


async def _contextualize_stage(
    *,
    document: Document,
    parsed: ParsedDocument,
    drafts: list[ChunkDraft],
    previous_for_draft: list[Chunk | None],
    context_fingerprint: str,
    embedding_fingerprint: str,
    runtime_settings: dict,
    version: DocumentVersion,
) -> IngestionContextState:
    """Stage 5: contextualize/enrich chunks with deterministic reuse."""
    safe_filename = redact_text_value(document.filename)[0]
    contextual_texts: list[str | None] = [None] * len(drafts)
    lexical_aliases: list[list[str]] = [[] for _ in drafts]
    missing_positions: list[int] = []
    for index, previous in enumerate(previous_for_draft):
        metadata = previous.block_metadata if previous is not None and isinstance(previous.block_metadata, dict) else {}
        pipeline_metadata = metadata.get(_PIPELINE_METADATA_KEY, {})
        if not isinstance(pipeline_metadata, dict):
            pipeline_metadata = {}
        if (
            previous is not None
            and isinstance(pipeline_metadata, dict)
            and pipeline_metadata.get("context_fingerprint") == context_fingerprint
            and previous.contextualized_content
        ):
            contextual_texts[index] = previous.contextualized_content
            prev_aliases = metadata.get("lexical_aliases")
            if isinstance(prev_aliases, list):
                lexical_aliases[index] = [
                    str(item).strip() for item in prev_aliases if str(item).strip()
                ]
        else:
            missing_positions.append(index)

    embedding_context_mode = str(
        runtime_settings.get("embedding_context_mode") or settings.embedding_context_mode
    )
    include_excerpt = embedding_context_mode != "clean_heading"
    missing_drafts = [drafts[index] for index in missing_positions]
    if missing_drafts and bool(runtime_settings.get("enable_llm_contextualizer", settings.enable_llm_contextualizer)):
        contextualization = await build_contextualized_contents_with_llm(
            filename=safe_filename,
            parsed=parsed,
            drafts=missing_drafts,
            runtime_settings=runtime_settings,
            max_prompt_tokens=int(runtime_settings.get("max_prompt_tokens", 6000)),
            include_excerpt=include_excerpt,
        )
        aliases_list = contextualization.aliases or [[] for _ in missing_drafts]
        for index, text, aliases in zip(missing_positions, contextualization.texts, aliases_list):
            contextual_texts[index] = text
            lexical_aliases[index] = [
                redact_text_value(str(item))[0] for item in aliases if str(item).strip()
            ]
        for warning in contextualization.warnings:
            if warning not in parsed.warnings:
                parsed.warnings.append(warning)
        version.parse_warnings = parsed.warnings
    else:
        for index in missing_positions:
            contextual_texts[index] = build_contextualized_content(
                filename=safe_filename,
                parsed=parsed,
                draft=drafts[index],
                include_excerpt=include_excerpt,
            )
    if any(text is None for text in contextual_texts):
        raise RuntimeError("contextualizer 未返回完整结果")
    return IngestionContextState(
        contextual_texts=[str(text) for text in contextual_texts],
        context_fingerprint=context_fingerprint,
        embedding_fingerprint=embedding_fingerprint,
        previous_by_signature={
            signature: previous
            for signature, previous in zip(_draft_signatures(drafts), previous_for_draft)
            if previous is not None
        },
        lexical_aliases=lexical_aliases,
    )


async def _embed_stage(
    *,
    drafts: list[ChunkDraft],
    previous_for_draft: list[Chunk | None],
    contextual_texts: list[str],
    force_full_reembed: bool,
    embedding_fingerprint: str,
    runtime_settings: dict,
    progress_cb: ProgressCb | None,
) -> IngestionEmbeddingState:
    """Stage 6: batch embedding with exact fingerprint reuse."""
    vectors: list[list[float] | None] = [None] * len(drafts)
    missing_positions: list[int] = []
    for index, previous in enumerate(previous_for_draft):
        metadata = previous.block_metadata if previous is not None and isinstance(previous.block_metadata, dict) else {}
        pipeline_metadata = metadata.get(_PIPELINE_METADATA_KEY, {})
        if not isinstance(pipeline_metadata, dict):
            pipeline_metadata = {}
        if (
            previous is not None
            and not force_full_reembed
            and pipeline_metadata.get("embedding_fingerprint") == embedding_fingerprint
            and previous.contextualized_content == contextual_texts[index]
            and previous.embedding is not None
        ):
            vectors[index] = list(previous.embedding)
        else:
            missing_positions.append(index)

    batch = max(1, settings.embed_batch_size)
    if is_volcengine_coding_embedding_url(str(runtime_settings.get("embedding_base_url") or "")):
        batch = min(batch, 8)
    if missing_positions:
        embedder = get_embedder(runtime_settings)
        for start in range(0, len(missing_positions), batch):
            positions = missing_positions[start : start + batch]
            embedded = await embedder.embed([contextual_texts[index] for index in positions])
            if len(embedded) != len(positions):
                raise RuntimeError("embedding 数量与待处理切片数量不一致")
            for index, vector in zip(positions, embedded):
                vectors[index] = vector
            done = len(drafts) - len(missing_positions) + min(len(missing_positions), start + batch)
            if progress_cb is not None:
                await progress_cb(45 + int(40 * done / len(drafts)))
    if any(vector is None for vector in vectors):
        raise RuntimeError("embedding 未返回完整结果")
    final_vectors = [list(vector) for vector in vectors if vector is not None]
    expected_dim = int(runtime_settings.get("embedding_dim", settings.embedding_dim))
    if len(final_vectors[0]) != expected_dim:
        raise RuntimeError(
            f"embedding 维度({len(final_vectors[0])})与配置 EMBEDDING_DIM({expected_dim})不一致,请修正配置后重建索引"
        )
    return IngestionEmbeddingState(vectors=final_vectors, embedding_fingerprint=embedding_fingerprint)


async def _persist_assets_chunks_stage(
    db: AsyncSession,
    *,
    document: Document,
    version: DocumentVersion,
    parsed: ParsedDocument,
    drafts: list[ChunkDraft],
    signatures: list[str],
    contextual_texts: list[str],
    vectors: list[list[float]],
    file_fingerprint: str,
    parser_fingerprint: str,
    context_fingerprint: str,
    embedding_fingerprint: str,
    previous_by_signature: dict[str, Chunk],
    lexical_aliases: list[list[str]] | None = None,
    fts_index_mode: str | None = None,
) -> None:
    """Stage 7: persist assets/chunks and finalize the version transaction."""
    # Provider work is complete. Replace the target version only inside this
    # final write transaction so failures never leave it empty.
    await db.execute(delete(Chunk).where(Chunk.document_version_id == version.id))
    await db.execute(
        delete(DocumentAsset).where(DocumentAsset.document_version_id == version.id)
    )
    await db.flush()
    asset_ids_by_draft_seq: dict[int, uuid.UUID] = {}
    asset_ids_by_ref: dict[str, uuid.UUID] = {}
    mineru_assets = parsed.metadata.get("mineru_assets") if isinstance(parsed.metadata, dict) else None
    mineru_artifacts = parsed.metadata.get("mineru_artifacts") if isinstance(parsed.metadata, dict) else None
    artifact_root = Path(version.file_path).parent / f"{version.id}_mineru_artifacts"
    for item in mineru_artifacts or []:
        if not isinstance(item, dict):
            continue
        file_path, asset_metadata = _materialize_mineru_payload(
            item,
            artifact_root=artifact_root,
            fallback_path=version.file_path,
        )
        artifact_id = uuid.uuid4()
        artifact_text = str(item.get("text") or item.get("content") or "")
        db.add(
            DocumentAsset(
                id=artifact_id,
                document_id=document.id,
                document_version_id=version.id,
                knowledge_base_id=document.knowledge_base_id,
                asset_type=str(item.get("asset_type") or item.get("type") or "mineru_json"),
                file_path=file_path,
                source_ref=str(item.get("source_ref") or item.get("file_ref") or ""),
                text=artifact_text,
                parser_name=parsed.parser_name,
                confidence=float(item.get("confidence", item.get("score", 1.0)) or 0.0),
                bbox=item.get("bbox"),
                asset_metadata=asset_metadata,
                content_hash=str(item.get("sha256") or _sha256_text(artifact_text)),
            )
        )
    for item in mineru_assets or []:
        if not isinstance(item, dict):
            continue
        asset_type = str(item.get("asset_type") or item.get("type") or "image")
        source_ref = str(item.get("source_ref") or item.get("file_ref") or "")
        text = str(item.get("text") or item.get("content") or "")
        service_file_ref = str(item.get("file_ref") or "")
        file_path, asset_metadata = _materialize_mineru_payload(
            item,
            artifact_root=artifact_root,
            fallback_path=version.file_path,
        )
        if service_file_ref and file_path == version.file_path:
            asset_metadata["artifact_unavailable"] = True
        asset_id = uuid.uuid4()
        db.add(
            DocumentAsset(
                id=asset_id,
                document_id=document.id,
                document_version_id=version.id,
                knowledge_base_id=document.knowledge_base_id,
                asset_type=asset_type,
                file_path=file_path,
                source_ref=source_ref,
                text=text,
                parser_name=str(item.get("parser_name") or parsed.parser_name),
                confidence=float(item.get("confidence", item.get("score", 1.0)) or 0.0),
                bbox=item.get("bbox"),
                asset_metadata=asset_metadata,
                content_hash=_sha256_text(text),
            )
        )
        if source_ref:
            asset_ids_by_ref[source_ref] = asset_id
        if service_file_ref and service_file_ref != source_ref:
            asset_ids_by_ref.setdefault(service_file_ref, asset_id)
    for draft in drafts:
        if draft.block_type not in {"image", "figure"} or not draft.asset_ref:
            continue
        materialized = asset_ids_by_ref.get(draft.asset_ref)
        if materialized is not None:
            # MinerU 资产已在上方以真实字节落盘;再建一个 file_path 为服务端相对
            # 路径的占位资产会让 chunk 链到悬空文件、真实 artifact 变成孤儿。
            asset_ids_by_draft_seq[draft.seq] = materialized
            continue
        asset_id = uuid.uuid4()
        db.add(DocumentAsset(id=asset_id, document_id=document.id, document_version_id=version.id, knowledge_base_id=document.knowledge_base_id, asset_type=draft.block_type, file_path=version.file_path if document.filename == draft.asset_ref else draft.asset_ref, source_ref=draft.source_ref or draft.asset_ref, text=draft.content, parser_name=draft.parser_name or parsed.parser_name, confidence=draft.parse_confidence, bbox=draft.bbox, asset_metadata=_diagnostic_metadata(draft.metadata), content_hash=_sha256_text(draft.content)))
        asset_ids_by_draft_seq[draft.seq] = asset_id
        asset_ids_by_ref[draft.asset_ref] = asset_id
    if asset_ids_by_draft_seq or asset_ids_by_ref:
        await db.flush()
    resolved_fts_mode = fts_index_mode or settings.fts_index_mode
    safe_filename = redact_text_value(document.filename)[0]
    aliases_per_draft = lexical_aliases or [[] for _ in drafts]
    for draft, signature, contextual_text, vector, aliases in zip(
        drafts, signatures, contextual_texts, vectors, aliases_per_draft
    ):
        block_metadata = _diagnostic_metadata(dict(draft.metadata or {}))
        if aliases:
            block_metadata["lexical_aliases"] = list(aliases)
        pipeline_metadata = {
            "signature": signature,
            "file_fingerprint": file_fingerprint,
            "parser_fingerprint": parser_fingerprint,
            "context_fingerprint": context_fingerprint,
            "embedding_fingerprint": embedding_fingerprint,
            "fts_mode": resolved_fts_mode,
        }
        previous = previous_by_signature.get(signature)
        previous_metadata = previous.block_metadata if previous is not None and isinstance(previous.block_metadata, dict) else {}
        previous_pipeline = previous_metadata.get(_PIPELINE_METADATA_KEY)
        if isinstance(previous_pipeline, dict):
            for key in ("graph_fingerprint", "graph_extraction"):
                if key in previous_pipeline:
                    pipeline_metadata[key] = previous_pipeline[key]
        block_metadata[_PIPELINE_METADATA_KEY] = pipeline_metadata
        asset_id = asset_ids_by_draft_seq.get(draft.seq) or asset_ids_by_ref.get(draft.asset_ref or "")
        fts_expr = build_chunk_tsvector_expr(
            filename=safe_filename,
            heading_path=draft.heading_path or "",
            content=draft.content or "",
            aliases=" ".join(aliases),
            contextual_text=contextual_text,
            mode=resolved_fts_mode,
        )
        db.add(Chunk(document_id=document.id, document_version_id=version.id, knowledge_base_id=document.knowledge_base_id, seq=draft.seq, content=draft.content, contextualized_content=contextual_text, heading_path=draft.heading_path, page_from=draft.page_from, page_to=draft.page_to, char_start=draft.char_start, char_end=draft.char_end, token_count=draft.token_count, block_type=draft.block_type, asset_id=asset_id, bbox=draft.bbox, source_ref=draft.source_ref, parser_name=draft.parser_name or parsed.parser_name, parse_confidence=draft.parse_confidence, content_hash=_sha256_text(draft.content), block_metadata=block_metadata, embedding=vector, fts_vector=fts_expr))
    await db.flush()


async def _persist_candidate_chunks_stage(
    db: AsyncSession,
    *,
    document: Document,
    version: DocumentVersion,
    parsed: ParsedDocument,
    drafts: list[ChunkDraft],
    signatures: list[str],
) -> None:
    """Persist only redacted, non-searchable candidates for governance review."""

    await db.execute(delete(Chunk).where(Chunk.document_version_id == version.id))
    await db.execute(
        delete(DocumentAsset).where(DocumentAsset.document_version_id == version.id)
    )
    await db.flush()
    quality = dict(version.parse_metadata.get("quality_report") or {})
    for draft, signature in zip(drafts, signatures):
        metadata = _diagnostic_metadata(dict(draft.metadata or {}))
        metadata[_PIPELINE_METADATA_KEY] = {
            "signature": signature,
            "candidate_fingerprint": version.candidate_fingerprint,
        }
        metadata["governance"] = {
            "quality_status": version.quality_status,
            "quality_rule_codes": list(quality.get("hard_failures") or []),
            "candidate_fingerprint": version.candidate_fingerprint,
        }
        metadata["provenance"] = [
            {
                "source_ref": draft.source_ref,
                "page_from": draft.page_from,
                "page_to": draft.page_to,
                "char_start": draft.char_start,
                "char_end": draft.char_end,
            }
        ]
        db.add(
            Chunk(
                document_id=document.id,
                document_version_id=version.id,
                knowledge_base_id=document.knowledge_base_id,
                seq=draft.seq,
                content=draft.content,
                contextualized_content=None,
                heading_path=draft.heading_path,
                page_from=draft.page_from,
                page_to=draft.page_to,
                char_start=draft.char_start,
                char_end=draft.char_end,
                token_count=draft.token_count,
                block_type=draft.block_type,
                asset_id=None,
                bbox=draft.bbox,
                source_ref=draft.source_ref,
                parser_name=draft.parser_name or parsed.parser_name,
                parse_confidence=draft.parse_confidence,
                content_hash=_sha256_text(draft.content),
                block_metadata=metadata,
                embedding=None,
                fts_vector=None,
            )
        )
    await db.flush()


def _recorded_redaction(version: DocumentVersion) -> tuple[str, str]:
    """Redaction policy and allowlist digest the candidate was parsed under.

    Like the quality policy: approving the reviewed candidate must not turn
    stale because the policy was upgraded or the allowlist edited since; a
    re-parse picks up both.
    """

    metadata = version.parse_metadata if isinstance(version.parse_metadata, dict) else {}
    redaction = metadata.get("redaction")
    if not isinstance(redaction, dict):
        # Candidates parsed before redaction metadata carried a policy version.
        return REDACTION_POLICY_VERSION, ""
    return (
        str(redaction.get("policy_version") or REDACTION_POLICY_VERSION),
        str(redaction.get("allowlist_sha256") or ""),
    )


def _recorded_quality_policy(version: DocumentVersion) -> str:
    """Quality policy the candidate was parsed under. The approval binds to
    the content the owner reviewed; deploying a newer policy must not turn
    every pending candidate stale, so the recorded policy is what the
    identity is checked against (a re-parse picks up the new policy)."""

    metadata = version.parse_metadata if isinstance(version.parse_metadata, dict) else {}
    report = metadata.get("quality_report")
    recorded = report.get("policy_version") if isinstance(report, dict) else None
    return str(recorded or metadata.get("policy_version") or QUALITY_POLICY_VERSION)


async def _load_approved_candidate(
    db: AsyncSession,
    version: DocumentVersion,
) -> tuple[ParsedDocument, list[ChunkDraft]] | None:
    if not isinstance(db, AsyncSession):
        return None
    chunks = list(
        await db.scalars(
            select(Chunk)
            .where(Chunk.document_version_id == version.id)
            .order_by(Chunk.seq)
        )
    )
    if not chunks:
        return None
    redaction_policy, redaction_allowlist = _recorded_redaction(version)
    expected_fingerprint = _candidate_fingerprint(
        version,
        parser_profile=version.parser_profile,
        parser_name=version.parser_name,
        normalized_text_hash=version.normalized_text_hash,
        quality_policy=_recorded_quality_policy(version),
        redaction_policy=redaction_policy,
        redaction_allowlist=redaction_allowlist,
    )
    if version.candidate_fingerprint != expected_fingerprint:
        return None
    for chunk in chunks:
        metadata = chunk.block_metadata if isinstance(chunk.block_metadata, dict) else {}
        pipeline = metadata.get(_PIPELINE_METADATA_KEY)
        if (
            not isinstance(pipeline, dict)
            or pipeline.get("candidate_fingerprint") != expected_fingerprint
            or chunk.embedding is not None
            or chunk.fts_vector is not None
        ):
            return None
    parsed = ParsedDocument(
        blocks=[
            Block(
                text=chunk.content,
                heading_path=[part.strip() for part in chunk.heading_path.split(">") if part.strip()],
                page=chunk.page_from,
                block_type=chunk.block_type,
                bbox=chunk.bbox,
                confidence=chunk.parse_confidence,
                parser_name=chunk.parser_name,
                source_ref=chunk.source_ref,
                metadata=dict(chunk.block_metadata or {}),
            )
            for chunk in chunks
        ],
        page_count=version.page_count,
        parser_name=version.parser_name,
        warnings=list(version.parse_warnings or []),
        metadata=dict(version.parse_metadata or {}),
    )
    drafts = [
        ChunkDraft(
            seq=chunk.seq,
            content=chunk.content,
            heading_path=chunk.heading_path,
            page_from=chunk.page_from,
            page_to=chunk.page_to,
            char_start=chunk.char_start,
            char_end=chunk.char_end,
            token_count=chunk.token_count,
            block_type=chunk.block_type,
            bbox=chunk.bbox,
            source_ref=chunk.source_ref,
            parser_name=chunk.parser_name,
            parse_confidence=chunk.parse_confidence,
            metadata=dict(chunk.block_metadata or {}),
        )
        for chunk in chunks
    ]
    return parsed, drafts


async def run_ingestion(
    db: AsyncSession,
    document: Document,
    *,
    version_id: uuid.UUID | None = None,
    progress_cb: ProgressCb | None = None,
    runtime_settings: dict | None = None,
    before_write: Callable[[], Awaitable[None]] | None = None,
) -> IngestionResult:
    """执行摄入治理；Worker 的 before_write 在每个写事务中锁定当前尝试。"""

    # MinerU 解析阶段的服务回调最高报到 70;后续阶段的固定值(30/45)不得让
    # 进度条倒退,统一在此做单调收敛。
    reported = -1

    async def report(p: int) -> None:
        nonlocal reported
        if progress_cb is None:
            return
        p = max(p, reported)
        if p == reported:
            return
        reported = p
        await progress_cb(p)

    version = await _resolve_stage(db, document, version_id)
    approved_candidate = (
        await _load_approved_candidate(db, version)
        if getattr(version, "review_status", "not_required") == "approved"
        else None
    )
    previous_chunks = await _load_previous_chunks(db, document, version)
    previous_version = await _load_previous_version(db, document, version)
    if runtime_settings is None:
        runtime_settings = await get_effective_settings(db)
    # Version/settings/chunk reuse are read before any external call. End the
    # read transaction so Vision, contextualization and embedding never hold a
    # database connection or lock.
    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.commit()
    if getattr(version, "review_status", "not_required") == "approved" and approved_candidate is None:
        if before_write is not None:
            await before_write()
        version.index_status = "stale"
        if isinstance(db, AsyncSession):
            await db.commit()
        observe_ingest_governance("stale")
        return IngestionResult(outcome="stale", chunk_count=0)
    chunking = resolve_chunking(getattr(version, "processing_options", None))
    context_source: ParsedDocument | None = None
    if approved_candidate is not None:
        # Candidate chunks already carry the corrections that the owner
        # approved; re-applying them here would only report false misses.
        parsed, drafts = approved_candidate
        parser_profile = version.parser_profile
    else:
        preparation = await _load_parse_normalize_stage(
            db, document, version, runtime_settings, progress_cb=report
        )
        parsed = preparation.parsed
        runtime_settings = preparation.runtime_settings
        parser_profile = preparation.parser_profile
        # Persist diagnostics before downstream provider calls.
        if before_write is not None:
            await before_write()
        if isinstance(db, AsyncSession):
            await db.commit()
        duplicate_of = await _register_normalized_fingerprint(
            db, document, version, before_write=before_write
        )
        if duplicate_of is not None:
            if before_write is not None:
                await before_write()
            version.duplicate_of_version_id = duplicate_of
            version.review_status = "not_required"
            version.index_status = "skipped"
            if isinstance(db, AsyncSession):
                await db.commit()
            observe_ingest_governance("duplicate")
            return IngestionResult(outcome="duplicate", chunk_count=0)
        drafts = _draft_chunks(parsed, chunking=chunking) if parsed.blocks else []
        corrections = resolve_corrections(getattr(version, "processing_options", None))
        if corrections:
            correction_report = apply_corrections(drafts, corrections)
            version.parse_metadata = {
                **dict(version.parse_metadata or {}),
                "corrections": correction_report.as_metadata(),
            }
            if correction_report.applied:
                # Context (document excerpt) and FTS text must describe the
                # corrected document, not the parse the owner just fixed.
                context_source = _corrected_context_source(parsed, drafts)
    await report(30)

    # Stage 5: chunk drafts.
    await report(45)

    previous_by_signature: dict[str, Chunk] = {}
    for chunk in previous_chunks:
        metadata = chunk.block_metadata if isinstance(chunk.block_metadata, dict) else {}
        pipeline_metadata = metadata.get(_PIPELINE_METADATA_KEY)
        if not isinstance(pipeline_metadata, dict):
            continue
        signature = str(pipeline_metadata.get("signature") or "")
        if signature:
            previous_by_signature[signature] = chunk

    (
        file_fingerprint,
        parser_fingerprint,
        context_fingerprint,
        embedding_fingerprint,
    ) = _pipeline_fingerprints(
        version=version,
        parsed=context_source or parsed,
        filename=redact_text_value(document.filename)[0],
        parser_profile=parser_profile,
        runtime_settings=runtime_settings,
        chunking=chunking,
    )
    signatures = _draft_signatures(drafts)
    approved_degraded = (
        version.quality_status == "degraded" and version.review_status == "approved"
    )
    redaction_review = (
        version.redaction_status == "review_required"
        and version.review_status != "approved"
    )
    if (
        version.quality_status in {"failed", "degraded"}
        and not approved_degraded
    ) or redaction_review:
        # The progress callback writes the job via a separate connection.
        # Report before fencing this write transaction to avoid waiting on our own lock.
        await report(95)
        if before_write is not None:
            await before_write()
        if drafts:
            await _persist_candidate_chunks_stage(
                db,
                document=document,
                version=version,
                parsed=parsed,
                drafts=drafts,
                signatures=signatures,
            )
        if version.quality_status == "degraded" or (
            redaction_review and version.quality_status != "failed"
        ):
            version.review_status = "pending"
            version.index_status = "candidate"
            outcome = "review_required"
        else:
            version.review_status = "not_required"
            version.index_status = "skipped"
            outcome = "rejected"
        observe_ingest_governance(outcome)
        return IngestionResult(outcome=outcome, chunk_count=len(drafts))
    previous_for_draft = [previous_by_signature.get(signature) for signature in signatures]

    context = await _contextualize_stage(
        document=document,
        parsed=context_source or parsed,
        drafts=drafts,
        previous_for_draft=previous_for_draft,
        context_fingerprint=context_fingerprint,
        embedding_fingerprint=embedding_fingerprint,
        runtime_settings=runtime_settings,
        version=version,
    )
    final_contextual_texts = context.contextual_texts

    embedding = await _embed_stage(
        drafts=drafts,
        previous_for_draft=previous_for_draft,
        contextual_texts=final_contextual_texts,
        force_full_reembed=_should_force_full_reembed(previous_version, version),
        embedding_fingerprint=embedding_fingerprint,
        runtime_settings=runtime_settings,
        progress_cb=progress_cb,
    )
    final_vectors = embedding.vectors

    await report(95)
    if before_write is not None:
        await before_write()
    await _persist_assets_chunks_stage(
        db,
        document=document,
        version=version,
        parsed=parsed,
        drafts=drafts,
        signatures=signatures,
        contextual_texts=final_contextual_texts,
        vectors=final_vectors,
        file_fingerprint=file_fingerprint,
        parser_fingerprint=parser_fingerprint,
        context_fingerprint=context_fingerprint,
        embedding_fingerprint=embedding_fingerprint,
        previous_by_signature=previous_by_signature,
        lexical_aliases=context.lexical_aliases,
        fts_index_mode=str(runtime_settings.get("fts_index_mode") or settings.fts_index_mode),
    )
    from app.services.data_platform_service import embedding_identity
    version.parse_metadata = {**(version.parse_metadata or {}), "embedding_identity": embedding_identity(runtime_settings)}
    version.index_status = "indexed"
    if version.review_status != "approved":
        version.review_status = "not_required"
    observe_ingest_governance("indexed")
    return IngestionResult(outcome="indexed", chunk_count=len(drafts))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
