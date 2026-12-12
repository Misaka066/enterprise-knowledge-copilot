import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from app.ingestion.processing_options import summarize_processing_options
from app.schemas.retrieval import CandidateOut


class DocumentConflictOut(BaseModel):
    document_id: uuid.UUID
    filename: str


class DocumentApplicabilityOut(BaseModel):
    """Whether the document's business rule applies today (I-07)."""

    status: Literal["unspecified", "effective", "not_yet_effective", "expired", "superseded"]
    effective_from: date | None = None
    effective_until: date | None = None
    superseded_by_document_id: uuid.UUID | None = None
    note: str = ""
    # Other documents served today whose filenames differ only by a year,
    # date or version mark and that no replacement link connects: probably
    # two versions of one rule, both used for answers until the owner links
    # them. A hint only; retrieval is unchanged.
    possible_conflicts: list[DocumentConflictOut] = Field(default_factory=list)


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    knowledge_base_id: uuid.UUID
    filename: str
    mime_type: str
    status: str
    current_version_id: uuid.UUID | None
    current_version_no: int | None = None
    effective_from: date | None = None
    effective_until: date | None = None
    supersedes_document_id: uuid.UUID | None = None
    applicability_note: str = ""
    applicability: DocumentApplicabilityOut | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("applicability_note", mode="before")
    @classmethod
    def _note_default(cls, value):
        # An unflushed row has not received the column default yet.
        return value or ""


class DocumentApplicabilityUpdate(BaseModel):
    """Owner-set applicability. Only the fields present are changed; ``null``
    clears a bound or the replacement link."""

    model_config = ConfigDict(extra="forbid")

    effective_from: date | None = None
    effective_until: date | None = None
    supersedes_document_id: uuid.UUID | None = None
    applicability_note: str = Field(default="", max_length=200)


class DocumentVersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    document_id: uuid.UUID
    version_no: int
    size_bytes: int
    page_count: int
    is_current: bool
    parser_profile: str = "fast"
    parser_name: str = "native"
    parse_warnings: list[str] = []
    parse_metadata: dict = Field(default_factory=dict)
    scan_status: str = "pending"
    scanned_at: datetime | None = None
    quality_status: str = "unassessed"
    review_status: str = "not_required"
    index_status: str = "pending"
    redaction_status: str = "pending"
    quality_score: float | None = None
    duplicate_of_version_id: uuid.UUID | None = None
    reviewed_by_id: uuid.UUID | None = None
    reviewed_at: datetime | None = None
    review_reason: str | None = None
    publish_status: str = "not_required"
    published_at: datetime | None = None
    published_by_id: uuid.UUID | None = None
    publish_reason: str | None = None
    # Correction texts can be large; the list only carries counts and chunking.
    processing_summary: dict = Field(
        default_factory=dict,
        validation_alias=AliasChoices("processing_summary", "processing_options"),
    )
    created_at: datetime

    @field_validator("processing_summary", mode="before")
    @classmethod
    def _summarize_processing_options(cls, value: object) -> dict:
        if isinstance(value, dict) and "correction_count" in value:
            return value
        return summarize_processing_options(value if isinstance(value, dict) else None)


class IngestJobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    document_id: uuid.UUID | None
    document_version_id: uuid.UUID | None = None
    knowledge_base_id: uuid.UUID | None = None
    type: str
    status: str
    progress: int
    progress_seq: int = 0
    heartbeat_at: datetime | None = None
    retryable: bool = False
    failure_kind: str | None = None
    retry_of_id: uuid.UUID | None = None
    manual_retry_allowed: bool = False
    error: str | None
    attempts: int
    created_at: datetime


class DocumentAssetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    knowledge_base_id: uuid.UUID
    asset_type: str
    source_ref: str
    text: str
    parser_name: str
    confidence: float
    bbox: dict | list[float] | None
    metadata: dict = Field(default_factory=dict, validation_alias="asset_metadata")
    content_hash: str
    created_at: datetime | None = None


class ReparseRequest(BaseModel):
    parser_profile: str = "auto"
    # Document-level chunking. Omitted values keep the version's existing
    # options (or the global defaults); a change always mints a new candidate.
    chunk_max_tokens: int | None = Field(default=None, ge=1)
    chunk_overlap_tokens: int | None = Field(default=None, ge=0)
    # Document-level cleaning rules (I-03). ``keep_hashes`` lists normalized
    # block hashes the repeated page-edge rule must not remove.
    remove_repeated_edges: bool | None = None
    keep_hashes: list[str] | None = Field(default=None, max_length=200)


class CleaningPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Omitted fields keep the version's current rules (same merge as reparse).
    remove_repeated_edges: bool | None = None
    keep_hashes: list[str] | None = Field(default=None, max_length=200)
    # Native profile to preview with; defaults to the version's own profile.
    parser_profile: Literal["fast", "balanced", "high_accuracy"] | None = None


class CleaningPreviewBlockOut(BaseModel):
    hash: str
    page: int
    block_index: int
    heading_path: str
    chars: int
    # Redacted excerpt of the block the rule targets; never the full source.
    snippet: str
    removed_now: bool
    removed_after: bool
    kept_by_owner: bool


class CleaningPreviewOut(BaseModel):
    # The version whose file was parsed (what a re-parse parses) and the one
    # whose cleaning rules count as "current" (what a re-parse inherits).
    version_id: uuid.UUID
    options_version_id: uuid.UUID
    document_id: uuid.UUID
    parser_name: str
    parser_profile: str
    # The preview re-parses natively with the version's (or the requested)
    # profile; a MinerU-parsed version or another profile may split blocks
    # differently, so the result is then only indicative.
    parser_mismatch: bool
    current_options: dict
    requested_options: dict
    normalized_text_hash_now: str
    normalized_text_hash_after: str
    changed: bool
    removed_now: int
    removed_after: int
    blocks: list[CleaningPreviewBlockOut]


class DocumentReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: str = Field(pattern="^(approve|reject)$")
    reason: str = Field(min_length=1, max_length=1000)


class DocumentReviewOut(BaseModel):
    version_id: uuid.UUID
    review_status: str
    index_status: str
    job_id: uuid.UUID | None = None


class DocumentPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: str = Field(pattern="^(publish|reject)$")
    reason: str = Field(min_length=1, max_length=1000)


class DocumentPublishOut(BaseModel):
    version_id: uuid.UUID
    document_id: uuid.UUID
    publish_status: str
    is_current: bool
    document_status: str


class DocumentCorrectionItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: uuid.UUID
    content: str = Field(min_length=1, max_length=20000)


class DocumentCorrectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_id: uuid.UUID
    reason: str = Field(min_length=1, max_length=1000)
    items: list[DocumentCorrectionItem] = Field(min_length=1, max_length=500)


class DocumentCorrectionOut(BaseModel):
    version_id: uuid.UUID
    source_version_id: uuid.UUID
    job_id: uuid.UUID
    version_no: int
    corrected_chunks: int


class TrialRetrievalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=2000)
    top_k: int | None = Field(default=None, ge=1, le=50)


class TrialCandidateOut(CandidateOut):
    from_preview_version: bool = False


class TrialRetrievalOut(BaseModel):
    version_id: uuid.UUID
    document_id: uuid.UUID
    query: str
    candidates: list[TrialCandidateOut]
    preview_hits: int


class QualityReportOut(BaseModel):
    version_id: uuid.UUID
    document_id: uuid.UUID
    quality_status: str
    review_status: str
    index_status: str
    redaction_status: str
    quality_score: float | None
    report: dict = Field(default_factory=dict)


class DocumentRenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=512)


class ParsePreviewBlockOut(BaseModel):
    chunk_id: uuid.UUID
    seq: int
    block_type: str
    asset_id: uuid.UUID | None
    heading_path: str
    page_from: int
    page_to: int
    parser_name: str
    parse_confidence: float
    source_ref: str
    snippet: str
    # Full processed text plus the source coordinates it was cut from, so a
    # reviewer can compare it with the original instead of a 500-char excerpt.
    content: str = ""
    content_hash: str = ""
    char_start: int = 0
    char_end: int = 0
    token_count: int = 0
    bbox: dict | list[float] | None = None
    corrected: bool = False


class ParseRouteSummaryOut(BaseModel):
    requested_profile: str = "auto"
    selected_engine: str = "native_pdf"
    quality_status: str = "passed"
    quality_score: float | None = None
    route_reasons: list[str] = Field(default_factory=list)
    complex_pages: list[int] = Field(default_factory=list)
    critical_pages: list[int] = Field(default_factory=list)
    fallback_engine: str | None = None


class ParsePreviewOut(BaseModel):
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    parser_profile: str
    parser_name: str
    warnings: list[str]
    page_count: int
    chunk_count: int
    asset_count: int
    parsers: list[str]
    route: ParseRouteSummaryOut | None = None
    blocks: list[ParsePreviewBlockOut]
    # Pagination over the version's chunks in seq order.
    offset: int = 0
    limit: int = 50
    has_more: bool = False
    version_no: int = 0
    is_current: bool = False
    index_status: str = "pending"
    review_status: str = "not_required"
    publish_status: str = "not_required"
    processing_options: dict = Field(default_factory=dict)
    corrections: dict = Field(default_factory=dict)
    # Locations only: removed page-edge blocks (hash/page/block/heading) and
    # structural findings with page/block/char span. Text stays in ``blocks``.
    cleaning: dict = Field(default_factory=dict)
    structure: dict = Field(default_factory=dict)
