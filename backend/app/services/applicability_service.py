"""Read-side applicability lookups shared by the documents and chat APIs (I-07).

Retrieval filters in SQL (:func:`app.retrieval.applicability.applicable_condition`);
these helpers describe the same judgement for rows the API already loaded, so a
document list and a historical citation say the same thing about "today".
"""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document, DocumentVersion
from app.retrieval.applicability import (
    Applicability,
    applicable_condition,
    business_today,
    describe_applicability,
    has_started,
    matter_anchor,
    possible_conflicts,
)


async def applicable_successors(
    db: AsyncSession, document_ids: list[uuid.UUID], today: date
) -> dict[uuid.UUID, Document]:
    """Predecessor id -> a successor that replaces it today (taken effect and
    serving a version)."""

    if not document_ids:
        return {}
    successors = list(
        await db.scalars(
            select(Document)
            .where(Document.supersedes_document_id.in_(document_ids))
            .order_by(Document.created_at, Document.id)
        )
    )
    by_predecessor: dict[uuid.UUID, Document] = {}
    for successor in successors:
        if successor.current_version_id is None or not has_started(successor, today):
            continue
        by_predecessor.setdefault(successor.supersedes_document_id, successor)
    return by_predecessor


async def describe_documents(
    db: AsyncSession, documents: list[Document], *, today: date | None = None
) -> dict[uuid.UUID, Applicability]:
    day = today or business_today()
    successors = await applicable_successors(db, [item.id for item in documents], day)
    return {
        document.id: describe_applicability(
            document, today=day, superseded_by=successors.get(document.id)
        )
        for document in documents
    }


async def served_conflicts(
    db: AsyncSession, documents: list[Document], *, today: date | None = None
) -> dict[uuid.UUID, list[tuple[uuid.UUID, str]]]:
    """Document id -> other documents served today in its knowledge base that
    look like the same matter and are not linked by a replacement (I-07).

    Only documents that are themselves served get an entry; the hint asks the
    owner to state which one replaces the other."""

    wanted = {
        document.id: anchor
        for document in documents
        if document.current_version_id is not None
        and (anchor := matter_anchor(document.filename)) is not None
    }
    if not wanted:
        return {}
    kb_ids = {document.knowledge_base_id for document in documents if document.id in wanted}
    # Only candidates that share an anchor with a listed document are loaded,
    # never the whole knowledge base; grouping by the exact key happens below.
    anchors = sorted(set(wanted.values()))
    day = today or business_today()
    rows = (
        await db.execute(
            select(Document.id, Document.knowledge_base_id, Document.filename).where(
                Document.knowledge_base_id.in_(kb_ids),
                Document.current_version_id.isnot(None),
                applicable_condition(day),
                or_(*(Document.filename.icontains(anchor, autoescape=True) for anchor in anchors)),
            )
        )
    ).all()
    names = {document_id: filename for document_id, _, filename in rows}
    groups = possible_conflicts([(row[0], row[1], row[2]) for row in rows])
    return {
        document_id: [(other, names[other]) for other in others]
        for document_id, others in groups.items()
        if document_id in wanted
    }


async def current_version_numbers(
    db: AsyncSession, documents: list[Document]
) -> dict[uuid.UUID, int]:
    """Document id -> version_no of its current version."""

    version_ids = [item.current_version_id for item in documents if item.current_version_id]
    if not version_ids:
        return {}
    rows = (
        await db.execute(
            select(DocumentVersion.document_id, DocumentVersion.version_no).where(
                DocumentVersion.id.in_(version_ids)
            )
        )
    ).all()
    return {document_id: version_no for document_id, version_no in rows}


def version_status(
    *,
    chunk_version_id: uuid.UUID | None,
    document: Document | None,
) -> str:
    """``deleted`` when the cited chunk or its document is gone, ``outdated``
    when the document now serves another version, else ``current``."""

    if chunk_version_id is None or document is None:
        return "deleted"
    if document.current_version_id != chunk_version_id:
        return "outdated"
    return "current"
