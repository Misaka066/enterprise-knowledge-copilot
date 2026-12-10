import uuid
from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, DateTime, Float, ForeignKey, Index, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class Document(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("knowledge_base_id", "filename", name="uq_documents_kb_filename"),
        CheckConstraint(
            "effective_from IS NULL OR effective_until IS NULL OR effective_from <= effective_until",
            name="ck_documents_effective_period",
        ),
    )

    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str]
    mime_type: Mapped[str] = mapped_column(default="")
    # 指向当前版本;为避免与 document_versions 的循环外键,这里不加 FK 约束
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # pending|parsing|review_required|indexed|rejected|failed
    status: Mapped[str] = mapped_column(default="pending")
    # Business applicability (I-07): inclusive calendar days in Asia/Shanghai
    # on which the rule in this document applies; NULL means unbounded. The
    # technical version and publish status never imply either.
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    # The document this one replaces. The old one leaves normal retrieval once
    # this one has taken effect with a served version, and does not come back
    # when this one lapses.
    supersedes_document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    applicability_note: Mapped[str] = mapped_column(String(200), default="", server_default="")


class DocumentVersion(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "version_no", name="uq_document_versions_document_no"),
        Index(
            "uq_document_versions_one_current",
            "document_id",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    version_no: Mapped[int] = mapped_column(default=1)
    file_path: Mapped[str]
    file_hash: Mapped[str] = mapped_column(default="")
    size_bytes: Mapped[int] = mapped_column(default=0)
    page_count: Mapped[int] = mapped_column(default=0)
    is_current: Mapped[bool] = mapped_column(default=False)
    parser_profile: Mapped[str] = mapped_column(default="fast")
    parser_name: Mapped[str] = mapped_column(default="native")
    parse_warnings: Mapped[list] = mapped_column(JSONB, default=list)
    parse_metadata: Mapped[dict] = mapped_column(JSONB, default=dict)
    scan_status: Mapped[str] = mapped_column(default="pending")
    scan_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    scanned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    quality_status: Mapped[str] = mapped_column(default="unassessed")
    review_status: Mapped[str] = mapped_column(default="not_required")
    index_status: Mapped[str] = mapped_column(default="pending")
    redaction_status: Mapped[str] = mapped_column(default="pending")
    quality_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    normalized_text_hash: Mapped[str | None] = mapped_column(nullable=True, index=True)
    duplicate_of_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("document_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    review_idempotency_key: Mapped[str | None] = mapped_column(nullable=True)
    candidate_fingerprint: Mapped[str | None] = mapped_column(nullable=True)
    # not_required (auto policy) | pending | published | rejected | superseded.
    # Technical indexing (index_status) never implies business publication.
    publish_status: Mapped[str] = mapped_column(String(16), default="not_required")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    publish_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    publish_idempotency_key: Mapped[str | None] = mapped_column(nullable=True)
    # Version-scoped ingestion inputs: {"chunking": {...}, "corrections": [...],
    # "derived_from_version_id": ...}. Cloned into every derived version.
    processing_options: Mapped[dict] = mapped_column(JSONB, default=dict)


class DocumentFingerprint(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "document_fingerprints"
    __table_args__ = (
        UniqueConstraint(
            "knowledge_base_id",
            "kind",
            "fingerprint",
            name="uq_document_fingerprints_kb_kind_value",
        ),
    )

    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    document_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("document_versions.id", ondelete="CASCADE"),
        index=True,
    )
    kind: Mapped[str]
    fingerprint: Mapped[str] = mapped_column(index=True)
