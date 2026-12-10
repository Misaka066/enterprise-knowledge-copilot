"""Reader-side evidence check for one citation (U-02).

The chat answer stores a redacted snapshot per citation; this endpoint lets
whoever may read the conversation open the cited block together with the rest
of its section, and says whether the cited version still serves and whether
the document's rule applies today. It never widens access: the caller needs
the conversation *and* current read permission on the knowledge base, a
historical version only shows its content to readers when the ordinary preview
would, and the original file stays owner-only.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.documents import _preview_visible_to_non_owner
from app.db import get_db
from app.deps import AuthContext, get_auth_context, require_kb_permission
from app.models.chunk import Chunk
from app.models.conversation import Citation, Conversation, Message
from app.models.document import Document, DocumentVersion
from app.models.knowledge_base import KnowledgeBase
from app.schemas.chat import (
    CitationApplicabilityOut,
    CitationContextBlockOut,
    CitationContextOut,
)
from app.services import applicability_service, chat_service

router = APIRouter()

_NOT_FOUND = "Citation not found"
CONTEXT_WINDOW_DEFAULT = 2
CONTEXT_WINDOW_MAX = 6


async def _is_kb_owner(kb_id: uuid.UUID, user, db: AsyncSession) -> bool:
    try:
        await require_kb_permission(kb_id, user, db, levels=("owner",))
    except HTTPException:
        return False
    return True


@router.get("/citations/{citation_id}/context", response_model=CitationContextOut)
async def citation_context(
    citation_id: uuid.UUID,
    window: Annotated[int, Query(ge=0, le=CONTEXT_WINDOW_MAX)] = CONTEXT_WINDOW_DEFAULT,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> CitationContextOut:
    user = context.user
    citation = await db.get(Citation, citation_id)
    message = await db.get(Message, citation.message_id) if citation is not None else None
    conversation = (
        await db.get(Conversation, message.conversation_id) if message is not None else None
    )
    if citation is None or message is None or conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    try:
        await chat_service.require_conversation_access(
            db, conversation, user, demo_session_id=context.demo_session_id
        )
    except HTTPException as exc:
        # Someone else's citation looks exactly like a missing one.
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND) from exc
        raise

    chunk = await db.get(Chunk, citation.chunk_id) if citation.chunk_id is not None else None
    document = await db.get(Document, chunk.document_id) if chunk is not None else None
    kb_id = (
        document.knowledge_base_id
        if document is not None
        else citation.source_knowledge_base_id
    )
    document_id = document.id if document is not None else citation.source_document_id
    if kb_id is None or document_id is None:
        # Legacy rows that kept no source identity have nothing to check against.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    # The snapshot was shown with the answer, but anything beyond it needs the
    # reader's current access to the knowledge base.
    await require_kb_permission(kb_id, user, db)
    kb = await db.get(KnowledgeBase, kb_id)

    version = (
        await db.get(DocumentVersion, chunk.document_version_id) if chunk is not None else None
    )
    if version is not None and document is not None and version.document_id != document.id:
        version = None
    applicability = None
    current_version_no = None
    if document is not None:
        described = (await applicability_service.describe_documents(db, [document]))[document.id]
        applicability = CitationApplicabilityOut(
            status=described.status,
            effective_from=described.effective_from,
            effective_until=described.effective_until,
            superseded_by_document_id=described.superseded_by_document_id,
        )
        current_version_no = (
            await applicability_service.current_version_numbers(db, [document])
        ).get(document.id)
    version_status = applicability_service.version_status(
        chunk_version_id=version.id if version is not None else None,
        document=document,
    )
    is_owner = await _is_kb_owner(kb_id, user, db)

    out = CitationContextOut(
        citation_id=citation.id,
        message_id=message.id,
        document_id=document_id,
        document_version_id=(
            version.id if version is not None else citation.source_document_version_id
        ),
        filename=(document.filename if document is not None else citation.source_filename),
        version_no=(version.version_no if version is not None else citation.source_version_no),
        knowledge_base_id=kb_id,
        knowledge_base_name=(kb.name if kb is not None else citation.source_knowledge_base_name),
        heading_path=citation.heading_path or "",
        page=citation.page or 0,
        source_ref=(chunk.source_ref if chunk is not None else citation.source_ref) or "",
        snapshot=citation.snippet or "",
        version_status=version_status,
        current_version_no=current_version_no,
        applicability=applicability,
        context_available=False,
        can_download_original=is_owner and version is not None,
    )
    if chunk is None or document is None or version is None:
        out.unavailable_reason = "source_deleted"
        return out
    if not (is_owner or _preview_visible_to_non_owner(version)):
        # Older versions may hold pre-redaction intermediate state; readers
        # keep the snapshot and are pointed at the current version instead.
        out.unavailable_reason = "historical_version"
        return out

    # The section is the contiguous run of blocks around the cited one that
    # share its heading path; a subsection in between ends the run. Fetch one
    # extra block on each side to know whether the section continues.
    nearby = {
        item.seq: item
        for item in await db.scalars(
            select(Chunk)
            .where(
                Chunk.document_version_id == version.id,
                Chunk.seq >= chunk.seq - window - 1,
                Chunk.seq <= chunk.seq + window + 1,
            )
            .order_by(Chunk.seq.asc())
        )
    }
    heading = chunk.heading_path or ""

    def run(step: int) -> tuple[list[Chunk], bool]:
        taken: list[Chunk] = []
        seq = chunk.seq + step
        while len(taken) < window:
            item = nearby.get(seq)
            if item is None or (item.heading_path or "") != heading:
                return taken, False
            taken.append(item)
            seq += step
        following = nearby.get(seq)
        return taken, following is not None and (following.heading_path or "") == heading

    before, out.more_before = run(-1)
    after, out.more_after = run(1)
    shown = [*reversed(before), chunk, *after]
    out.blocks = [
        CitationContextBlockOut(
            chunk_id=item.id,
            seq=item.seq,
            block_type=item.block_type or "text",
            heading_path=item.heading_path or "",
            page_from=item.page_from or 0,
            page_to=item.page_to or 0,
            source_ref=item.source_ref or "",
            content=item.content,
            cited=item.id == chunk.id,
        )
        for item in shown
    ]
    out.context_available = True
    out.can_open_preview = True
    return out
