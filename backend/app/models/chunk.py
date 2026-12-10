import uuid

from pgvector.sqlalchemy import Vector
from sqlalchemy import Float, ForeignKey, Text
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.models.base import Base, TimestampMixin, UUIDMixin


class Chunk(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "chunks"

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    document_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("document_versions.id", ondelete="CASCADE"), index=True
    )
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )

    seq: Mapped[int] = mapped_column(default=0)
    content: Mapped[str] = mapped_column(Text)
    # 阶段三 Contextual Retrieval:带文档级上下文的增强文本
    contextualized_content: Mapped[str | None] = mapped_column(Text, nullable=True)

    heading_path: Mapped[str] = mapped_column(default="")
    page_from: Mapped[int] = mapped_column(default=0)
    page_to: Mapped[int] = mapped_column(default=0)
    char_start: Mapped[int] = mapped_column(default=0)
    char_end: Mapped[int] = mapped_column(default=0)
    token_count: Mapped[int] = mapped_column(default=0)
    block_type: Mapped[str] = mapped_column(default="text")
    asset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("document_assets.id"), nullable=True
    )
    bbox: Mapped[dict | list[float] | None] = mapped_column(JSONB, nullable=True)
    source_ref: Mapped[str] = mapped_column(default="")
    parser_name: Mapped[str] = mapped_column(default="native")
    parse_confidence: Mapped[float] = mapped_column(Float, default=1.0)
    content_hash: Mapped[str] = mapped_column(default="")
    block_metadata: Mapped[dict] = mapped_column(JSONB, default=dict)

    # 向量列,维度由 settings.embedding_dim 决定(切换模型需 reindex)
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(settings.embedding_dim), nullable=True
    )
    # 关键词检索列(W3 填充;可用 GIN 索引 + 触发器/生成列)
    fts_vector: Mapped[str | None] = mapped_column(TSVECTOR, nullable=True)
