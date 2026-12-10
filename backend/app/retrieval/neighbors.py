"""Same-section neighbour expansion for retrieved evidence (R-02 follow-up).

A hit often lands on the step that mentions the keyword while the premise,
scope or exception sits in the adjacent chunk of the same section. Within a
small owner-set budget, the chunks immediately before and after the strongest
hits are added next to them — but only when they belong to the same document
version, the same heading path (a section boundary ends the expansion; without
headings the expansion stays on the seed's page), the same authorised
knowledge bases and the version that is actually served.
Neighbours are marked with ``neighbor_of`` so packing, tracing and the
retrieval debug view can tell retrieval hits from structural additions.
"""

from __future__ import annotations

import uuid

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.chunk import Chunk
from app.models.document import Document
from app.retrieval.vector_search import Candidate, served_version_condition

NEIGHBOR_EXPANSION_MAX = 20


def neighbor_statement(
    wanted: list[tuple[uuid.UUID, int]],
    kb_ids: list[uuid.UUID] | None,
    preview_version_ids: list[uuid.UUID] | None = None,
):
    """Select the wanted (version, seq) chunks under the same authorisation and
    served-version constraints as retrieval itself."""

    stmt = (
        select(Chunk)
        .join(Document, Document.id == Chunk.document_id)
        .where(
            or_(
                *[
                    and_(Chunk.document_version_id == version_id, Chunk.seq == seq)
                    for version_id, seq in wanted
                ]
            ),
            served_version_condition(preview_version_ids),
        )
    )
    if kb_ids is not None:
        stmt = stmt.where(Chunk.knowledge_base_id.in_(kb_ids))
    return stmt


def _neighbor_candidate(chunk: Chunk, seed: Candidate) -> Candidate:
    return Candidate(
        chunk_id=chunk.id,
        document_id=chunk.document_id,
        document_version_id=chunk.document_version_id,
        knowledge_base_id=chunk.knowledge_base_id,
        seq=chunk.seq,
        content=chunk.content,
        heading_path=chunk.heading_path,
        page_from=chunk.page_from,
        page_to=chunk.page_to,
        # A neighbour never outranks the hit it was pulled in for.
        score=seed.score,
        rerank_score=seed.rerank_score,
        block_type=chunk.block_type,
        asset_id=chunk.asset_id,
        source_ref=chunk.source_ref,
        parser_name=chunk.parser_name,
        parse_confidence=chunk.parse_confidence,
        bbox=chunk.bbox,
        neighbor_of=seed.chunk_id,
        char_start=int(getattr(chunk, "char_start", 0) or 0),
        char_end=int(getattr(chunk, "char_end", 0) or 0),
    )


def plan_neighbor_keys(candidates: list[Candidate], budget: int) -> list[tuple[uuid.UUID, int]]:
    """(version, seq) pairs to look up, strongest seeds first, bounded by budget."""

    present = {(candidate.document_version_id, candidate.seq) for candidate in candidates}
    wanted: list[tuple[uuid.UUID, int]] = []
    for seed in candidates:
        if seed.neighbor_of is not None:
            continue
        for seq in (seed.seq - 1, seed.seq + 1):
            key = (seed.document_version_id, seq)
            if seq < 0 or key in present or key in wanted:
                continue
            wanted.append(key)
        if len(wanted) >= budget * 2:
            break
    return wanted


def same_section(seed: Candidate, chunk: Chunk) -> bool:
    """Whether an adjacent chunk still belongs to the seed's section.

    With heading paths the section boundary is exact. Without them (the fast
    PDF route keeps no headings) the only structure left is the page: the
    expansion then stays on a page the seed also covers, so a chapter's last
    paragraph on the previous page is never pulled in as the "premise" of the
    next chapter's first one.
    """

    seed_heading = seed.heading_path or ""
    chunk_heading = chunk.heading_path or ""
    if seed_heading or chunk_heading:
        return seed_heading == chunk_heading
    seed_from, seed_to = int(seed.page_from or 0), int(seed.page_to or 0)
    chunk_from, chunk_to = int(chunk.page_from or 0), int(chunk.page_to or 0)
    if seed_from <= 0 or chunk_from <= 0:
        # Non-paginated sources (plain text) have no boundary to respect.
        return True
    return chunk_from <= max(seed_to, seed_from) and max(chunk_to, chunk_from) >= seed_from


def attach_neighbors(
    candidates: list[Candidate],
    rows: dict[tuple[uuid.UUID, int], Chunk],
    budget: int,
) -> list[Candidate]:
    """Place each fetched neighbour right after its seed, same section only."""

    if budget <= 0 or not rows:
        return list(candidates)
    result: list[Candidate] = []
    seen = {candidate.chunk_id for candidate in candidates}
    added = 0
    for seed in candidates:
        result.append(seed)
        if seed.neighbor_of is not None or added >= budget:
            continue
        for seq in (seed.seq - 1, seed.seq + 1):
            if added >= budget:
                break
            chunk = rows.get((seed.document_version_id, seq))
            if chunk is None or chunk.id in seen:
                continue
            if not same_section(seed, chunk):
                # Section boundary: the adjacent chunk belongs to another topic.
                continue
            if not (chunk.content or "").strip():
                continue
            result.append(_neighbor_candidate(chunk, seed))
            seen.add(chunk.id)
            added += 1
    return result


async def expand_same_section_neighbors(
    db: AsyncSession,
    candidates: list[Candidate],
    kb_ids: list[uuid.UUID] | None,
    *,
    budget: int,
    preview_version_ids: list[uuid.UUID] | None = None,
) -> list[Candidate]:
    """Add up to ``budget`` same-section neighbours of the strongest hits."""

    budget = max(0, min(int(budget or 0), NEIGHBOR_EXPANSION_MAX))
    if budget <= 0 or not candidates or kb_ids == []:
        return list(candidates)
    wanted = plan_neighbor_keys(candidates, budget)
    if not wanted:
        return list(candidates)
    rows = {
        (chunk.document_version_id, chunk.seq): chunk
        for chunk in (
            await db.scalars(neighbor_statement(wanted, kb_ids, preview_version_ids))
        ).all()
    }
    return attach_neighbors(candidates, rows, budget)

