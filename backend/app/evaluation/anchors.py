"""Evidence anchors that survive re-indexing (W-05).

An evaluation question names its gold evidence by text, not by chunk UUID:
re-indexing or re-parsing a document serves new chunks with new ids, so a
stored chunk id silently turns a correct retrieval into a miss. Each anchor is resolved at run
time against the chunks the run actually serves.

Two anchor forms are stored:

- ``{"document_id", "quote", "quote_sha256", "heading_path"?}``: resolved here.
  The quote is looked up inside that document only. Overlapping chunks of the
  document can all contain it; any of them satisfies the anchor.
- a plain quote string: the imported-suite format. Those suites re-resolve
  their quotes into ``expected_chunk_ids`` on every sync, so run-time scoring
  keeps using the ids and their metrics stay comparable with the protected
  baseline. One question never mixes the two forms.

A question whose anchors cannot all be resolved is ``unscorable`` with a
reason. It is counted on its own and never scored as a retrieval miss.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable

from app.evaluation.resume_dataset import normalized_quote

MAX_QUOTE_CHARS = 2000

ANCHOR_DOCUMENT_NOT_SERVED = "anchor_document_not_served"
ANCHOR_QUOTE_NOT_FOUND = "anchor_quote_not_found"
ANCHOR_AMBIGUOUS = "anchor_ambiguous"
ANCHOR_INVALID = "anchor_invalid"
# More matching chunks than overlap explains: the quote is too generic.
MAX_CHUNKS_PER_ANCHOR = 3
LEGACY_CHUNKS_NOT_SERVED = "legacy_chunk_ids_not_served"


class EvidenceAnchorError(ValueError):
    pass


def quote_digest(quote: str) -> str:
    return hashlib.sha256(quote.encode("utf-8")).hexdigest()


def normalize_anchor(raw: Any) -> str | dict[str, Any]:
    """Validate one stored or submitted anchor and return its canonical form."""

    if isinstance(raw, str):
        if not raw.strip():
            raise EvidenceAnchorError("evidence_anchor_empty")
        if len(raw) > MAX_QUOTE_CHARS:
            raise EvidenceAnchorError("evidence_anchor_too_long")
        return raw
    if not isinstance(raw, dict):
        raise EvidenceAnchorError("evidence_anchor_invalid")
    unknown = set(raw) - {"document_id", "quote", "quote_sha256", "heading_path"}
    if unknown:
        raise EvidenceAnchorError("evidence_anchor_unknown_field")
    try:
        document_id = str(uuid.UUID(str(raw.get("document_id"))))
    except (TypeError, ValueError) as exc:
        raise EvidenceAnchorError("evidence_anchor_document_id_invalid") from exc
    quote = raw.get("quote")
    if not isinstance(quote, str) or not quote.strip():
        raise EvidenceAnchorError("evidence_anchor_empty")
    if len(quote) > MAX_QUOTE_CHARS:
        raise EvidenceAnchorError("evidence_anchor_too_long")
    digest = quote_digest(quote)
    supplied = raw.get("quote_sha256")
    if supplied is not None and supplied != digest:
        raise EvidenceAnchorError("evidence_anchor_quote_sha256_mismatch")
    heading_path = raw.get("heading_path")
    if heading_path is not None and not isinstance(heading_path, str):
        raise EvidenceAnchorError("evidence_anchor_heading_path_invalid")
    anchor: dict[str, Any] = {"document_id": document_id, "quote": quote, "quote_sha256": digest}
    if heading_path:
        anchor["heading_path"] = heading_path
    return anchor


def normalize_anchors(raw: Iterable[Any] | None) -> list[str | dict[str, Any]] | None:
    if raw is None:
        return None
    anchors = [normalize_anchor(item) for item in raw]
    if len({isinstance(anchor, dict) for anchor in anchors}) > 1:
        raise EvidenceAnchorError("evidence_anchors_mixed")
    return anchors


def document_anchors(raw: Iterable[Any] | None) -> list[Any]:
    """The document-scoped anchors resolved at run time."""

    return [anchor for anchor in raw or [] if not isinstance(anchor, str)]


def anchor_identity(anchor: Any) -> str:
    """Stable text for dataset hashing; a plain quote keeps its old value."""

    if isinstance(anchor, dict):
        return json.dumps(anchor, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return str(anchor)


@dataclass(frozen=True)
class ServedChunk:
    id: str
    document_id: str
    version_id: str
    seq: int
    heading_path: str
    content: str


@dataclass
class AnchorResolution:
    groups: list[set[str]] | None = None
    unscorable_reason: str | None = None
    mapping: list[dict[str, Any]] = field(default_factory=list)


def resolve_anchors(anchors: list[Any], chunks: list[ServedChunk]) -> AnchorResolution:
    """Bind every document anchor to the served chunks containing its quote.

    Each anchor becomes one evidence group satisfied by any of its chunks.
    The first anchor that cannot be bound makes the whole question unscorable:
    scoring the remaining anchors alone would overstate recall.
    """

    normalized_chunks = [(chunk, normalized_quote(chunk.content)) for chunk in chunks]
    served_documents = {chunk.document_id for chunk in chunks}
    groups: list[set[str]] = []
    mapping: list[dict[str, Any]] = []
    for raw in anchors:
        try:
            anchor = normalize_anchor(raw)
        except EvidenceAnchorError:
            return AnchorResolution(unscorable_reason=ANCHOR_INVALID, mapping=mapping)
        if not isinstance(anchor, dict):
            return AnchorResolution(unscorable_reason=ANCHOR_INVALID, mapping=mapping)
        document_id = anchor["document_id"]
        if document_id not in served_documents:
            return AnchorResolution(unscorable_reason=ANCHOR_DOCUMENT_NOT_SERVED, mapping=mapping)
        needle = normalized_quote(anchor["quote"])
        matches = sorted(
            (chunk for chunk, text in normalized_chunks
             if chunk.document_id == document_id and needle in text),
            key=lambda chunk: (chunk.seq, chunk.id),
        )
        if not matches:
            return AnchorResolution(unscorable_reason=ANCHOR_QUOTE_NOT_FOUND, mapping=mapping)
        if len(matches) > MAX_CHUNKS_PER_ANCHOR:
            return AnchorResolution(unscorable_reason=ANCHOR_AMBIGUOUS, mapping=mapping)
        groups.append({chunk.id for chunk in matches})
        heading_path = anchor.get("heading_path")
        mapping.append({
            "document_id": document_id,
            "version_id": matches[0].version_id,
            "quote_sha256": anchor["quote_sha256"],
            "matching_chunk_ids": [chunk.id for chunk in matches],
            # Informational: a changed heading does not unbind the quote.
            "heading_path_matched": (
                None if heading_path is None
                else any(chunk.heading_path == heading_path for chunk in matches)
            ),
        })
    return AnchorResolution(groups=groups, mapping=mapping)
