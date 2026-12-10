"""pgvector 单路向量检索。"""
import uuid
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.retrieval.applicability import applicable_condition
from app.retrieval.snapshot_scope import current_snapshot_versions


@dataclass
class Candidate:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    knowledge_base_id: uuid.UUID
    seq: int
    content: str
    heading_path: str
    page_from: int
    page_to: int
    score: float
    rerank_score: float = 0.0
    vector_score: float = 0.0
    keyword_score: float = 0.0
    fusion_score: float = 0.0
    block_type: str = "text"
    asset_id: uuid.UUID | None = None
    source_ref: str = ""
    parser_name: str = "native"
    parse_confidence: float = 1.0
    bbox: dict | list[float] | None = None
    # Per-query fused ranks describe retrieval provenance, not semantic support.
    query_ranks: dict[str, int] = field(default_factory=dict)
    # Set when the chunk was not retrieved but added as the same-section
    # neighbour of the hit it points at.
    neighbor_of: uuid.UUID | None = None
    char_start: int = 0
    char_end: int = 0


def served_version_condition(
    preview_version_ids: list[uuid.UUID] | None = None, *, today: date | None = None
):
    """Only the current version of a document that applies today is
    searchable, unless an owner trial names an indexed-but-unpublished
    version: that version then stands in for its document's current version
    instead of being added next to it, and the trial ignores the document's
    applicability because the owner asked for that version explicitly."""

    snapshot_ids = current_snapshot_versions()
    if snapshot_ids is not None:
        if preview_version_ids:
            raise ValueError("snapshot_preview_mutually_exclusive")
        return Chunk.document_version_id.in_(snapshot_ids)
    current = and_(
        Chunk.document_version_id == Document.current_version_id,
        applicable_condition(today),
    )
    if not preview_version_ids:
        return current
    previewed_documents = select(DocumentVersion.document_id).where(
        DocumentVersion.id.in_(preview_version_ids)
    )
    return or_(
        and_(current, Document.id.notin_(previewed_documents)),
        Chunk.document_version_id.in_(preview_version_ids),
    )


async def vector_search(
    db: AsyncSession,
    query_embedding: list[float],
    kb_ids: list[uuid.UUID] | None,
    top_k: int,
    *,
    preview_version_ids: list[uuid.UUID] | None = None,
) -> list[Candidate]:
    if kb_ids == []:
        return []

    distance = Chunk.embedding.cosine_distance(query_embedding).label("dist")
    stmt = (
        select(Chunk, distance)
        .join(Document, Document.id == Chunk.document_id)
        .where(
            Chunk.embedding.isnot(None),
            served_version_condition(preview_version_ids),
        )
    )
    if kb_ids is not None:
        stmt = stmt.where(Chunk.knowledge_base_id.in_(kb_ids))
    stmt = stmt.order_by(distance).limit(top_k)

    rows = await db.execute(stmt)
    candidates: list[Candidate] = []
    for chunk, dist in rows.all():
        candidates.append(
            Candidate(
                chunk_id=chunk.id,
                document_id=chunk.document_id,
                document_version_id=chunk.document_version_id,
                knowledge_base_id=chunk.knowledge_base_id,
                seq=chunk.seq,
                content=chunk.content,
                heading_path=chunk.heading_path,
                page_from=chunk.page_from,
                page_to=chunk.page_to,
                score=1 - float(dist),
                vector_score=1 - float(dist),
                block_type=chunk.block_type,
                asset_id=chunk.asset_id,
                source_ref=chunk.source_ref,
                parser_name=chunk.parser_name,
                parse_confidence=chunk.parse_confidence,
                bbox=chunk.bbox,
                char_start=int(getattr(chunk, "char_start", 0) or 0),
                char_end=int(getattr(chunk, "char_end", 0) or 0),
            )
        )
    return candidates
