"""Suggest document anchors for evaluation questions scored by chunk ids (W-05).

Re-indexing or re-parsing a document serves a new version with new chunk ids,
so a stored ``expected_chunk_ids`` entry can point at a chunk that is no
longer served, or, once its version's chunks are gone, no longer exists. For
every such question this script proposes ``{document_id, heading_path, quote,
quote_sha256}`` anchors taken from the old chunk's text and checked against
the chunks served today.

The script only reads: it runs in a read-only transaction and writes a JSON
file for a person to review. Confirmed anchors are applied through
``PATCH /eval/questions/{id}``.

    PYTHONPATH=. uv run --locked python -m scripts.suggest_eval_anchors \\
        --output /tmp/anchor-suggestions.json [--kb-id <uuid>]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.evaluation.anchors import MAX_CHUNKS_PER_ANCHOR, document_anchors, quote_digest
from app.evaluation.resume_dataset import normalized_quote

MIN_QUOTE_CHARS = 8
MAX_QUOTE_CHARS = 200
_SENTENCE_END = re.compile(r"(?<=[。！？；!?;])")


@dataclass(frozen=True)
class ChunkText:
    id: str
    document_id: str
    version_id: str
    heading_path: str
    content: str
    content_hash: str


def _quote_candidates(content: str) -> list[str]:
    """Lines and sentences of the old chunk, longest first."""

    pieces: list[str] = []
    for line in content.splitlines():
        line = line.strip()
        pieces.append(line)
        pieces.extend(part.strip() for part in _SENTENCE_END.split(line))
    candidates = []
    for piece in dict.fromkeys(pieces):
        piece = piece[:MAX_QUOTE_CHARS].strip()
        if len(normalized_quote(piece)) >= MIN_QUOTE_CHARS:
            candidates.append(piece)
    return sorted(dict.fromkeys(candidates), key=len, reverse=True)


def suggest_for_question(
    question: dict[str, Any],
    old_chunks: dict[str, ChunkText],
    served_by_document: dict[str, list[ChunkText]],
) -> dict[str, Any]:
    """Pure suggestion logic for one question; see the module docstring."""

    suggestions: list[dict[str, Any]] = []
    anchors: list[dict[str, Any]] = []
    for chunk_id in question["expected_chunk_ids"]:
        chunk = old_chunks.get(chunk_id)
        if chunk is None:
            suggestions.append({"chunk_id": chunk_id, "status": "chunk_missing"})
            continue
        served = served_by_document.get(chunk.document_id, [])
        served_text = [(item, normalized_quote(item.content)) for item in served]
        chosen = None
        for quote in _quote_candidates(chunk.content):
            needle = normalized_quote(quote)
            matches = [item for item, text in served_text if needle in text]
            if 1 <= len(matches) <= MAX_CHUNKS_PER_ANCHOR:
                chosen = (quote, matches)
                break
        if chosen is None:
            suggestions.append({
                "chunk_id": chunk_id,
                "document_id": chunk.document_id,
                "status": "document_not_served" if not served else "quote_not_in_served_version",
            })
            continue
        quote, matches = chosen
        anchor = {
            "document_id": chunk.document_id,
            "quote": quote,
            "quote_sha256": quote_digest(quote),
        }
        if chunk.heading_path:
            anchor["heading_path"] = chunk.heading_path
        suggestions.append({
            "chunk_id": chunk_id,
            "document_id": chunk.document_id,
            "status": "suggested",
            "chunk_still_served": any(item.id == chunk.id for item in served),
            "same_content_served": any(
                chunk.content_hash and item.content_hash == chunk.content_hash for item in served
            ),
            "matching_served_chunk_ids": [item.id for item in matches],
            "anchor": anchor,
        })
        if all(existing["quote"] != quote or existing["document_id"] != chunk.document_id
               for existing in anchors):
            anchors.append(anchor)
    ready = bool(suggestions) and all(item["status"] == "suggested" for item in suggestions)
    return {
        "question_id": question["id"],
        "case_id": question.get("case_id"),
        "question": question["question"],
        "ready": ready,
        "suggestions": suggestions,
        "proposed_evidence_anchors": anchors if ready else [],
    }


async def _collect(kb_id: uuid.UUID | None) -> dict[str, Any]:
    from sqlalchemy import select, text

    from app.db import SessionLocal
    from app.models.chunk import Chunk
    from app.models.document import Document
    from app.models.eval import EvalQuestion
    from app.retrieval.vector_search import served_version_condition

    async with SessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        query = select(EvalQuestion).order_by(EvalQuestion.created_at.asc())
        if kb_id is not None:
            query = query.where(EvalQuestion.knowledge_base_id == kb_id)
        # Plain dicts: the ORM rows expire when the read-only transaction ends.
        questions = [
            {
                "id": str(question.id),
                "case_id": question.case_id,
                "question": question.question,
                "expected_chunk_ids": [str(item) for item in question.expected_chunk_ids],
            }
            for question in await db.scalars(query)
            if question.expected_chunk_ids and not document_anchors(question.evidence_anchors)
        ]
        wanted: set[uuid.UUID] = set()
        for question in questions:
            for item in question["expected_chunk_ids"]:
                try:
                    wanted.add(uuid.UUID(item))
                except ValueError:
                    continue

        def as_text(chunk: Chunk) -> ChunkText:
            return ChunkText(
                id=str(chunk.id), document_id=str(chunk.document_id),
                version_id=str(chunk.document_version_id), heading_path=chunk.heading_path or "",
                content=chunk.content, content_hash=chunk.content_hash or "",
            )

        old_chunks = {
            str(chunk.id): as_text(chunk)
            for chunk in await db.scalars(select(Chunk).where(Chunk.id.in_(wanted)))
        } if wanted else {}
        document_ids = {uuid.UUID(chunk.document_id) for chunk in old_chunks.values()}
        served_by_document: dict[str, list[ChunkText]] = {}
        if document_ids:
            served = await db.scalars(
                select(Chunk)
                .join(Document, Document.id == Chunk.document_id)
                .where(Chunk.document_id.in_(document_ids), served_version_condition())
            )
            for chunk in served:
                served_by_document.setdefault(str(chunk.document_id), []).append(as_text(chunk))
        await db.rollback()

    rows = [suggest_for_question(question, old_chunks, served_by_document) for question in questions]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "knowledge_base_id": str(kb_id) if kb_id else None,
        "summary": {
            "questions": len(rows),
            "ready": sum(1 for row in rows if row["ready"]),
            "needs_review": sum(1 for row in rows if not row["ready"]),
        },
        "questions": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="suggest document anchors for chunk-id evaluation questions")
    parser.add_argument("--output", required=True)
    parser.add_argument("--kb-id", type=uuid.UUID)
    args = parser.parse_args()
    payload = asyncio.run(_collect(args.kb_id))
    Path(args.output).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload["summary"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
