import uuid

from sqlalchemy import Float, ForeignKey, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class DocumentAsset(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "document_assets"

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id"), index=True
    )
    document_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("document_versions.id"), index=True
    )
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id"), index=True
    )

    asset_type: Mapped[str] = mapped_column(default="image")
    file_path: Mapped[str] = mapped_column(default="")
    source_ref: Mapped[str] = mapped_column(default="")
    text: Mapped[str] = mapped_column(Text, default="")
    parser_name: Mapped[str] = mapped_column(default="native")
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    bbox: Mapped[dict | list[float] | None] = mapped_column(JSONB, nullable=True)
    asset_metadata: Mapped[dict] = mapped_column("metadata", JSONB, default=dict)
    content_hash: Mapped[str] = mapped_column(default="")
