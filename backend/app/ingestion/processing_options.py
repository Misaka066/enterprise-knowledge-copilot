"""Version-scoped ingestion inputs: chunking parameters and owner corrections.

``DocumentVersion.processing_options`` is the only carrier for these inputs so
that a derived version (reindex, reparse, correction) reproduces the same
chunking and the same corrections without hidden global state. Everything here
is deterministic and free of I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re

from app.config import settings
from app.ingestion.base import ChunkDraft
from app.ingestion.cleaning import MAX_KEEP_HASHES, CleaningOptions
from app.ingestion.tokenizer import estimate_tokens

CHUNK_MAX_TOKENS_RANGE = (64, 4000)
CHUNK_OVERLAP_TOKENS_MAX = 500
MAX_CORRECTIONS_PER_VERSION = 500
MAX_CORRECTION_CHARS = 20000
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


class InvalidProcessingOptions(ValueError):
    pass


@dataclass(frozen=True)
class ChunkingOptions:
    max_tokens: int
    overlap_tokens: int

    def as_options(self) -> dict:
        return {"max_tokens": self.max_tokens, "overlap_tokens": self.overlap_tokens}


@dataclass(frozen=True)
class CorrectionReport:
    applied: int
    unapplied: int
    applied_hashes: tuple[str, ...]

    def as_metadata(self) -> dict:
        return {
            "applied": self.applied,
            "unapplied": self.unapplied,
            "applied_hashes": list(self.applied_hashes),
        }


def validate_chunking(max_tokens: int | None, overlap_tokens: int | None) -> dict | None:
    """Return the chunking option payload for a request, or None when unset."""

    if max_tokens is None and overlap_tokens is None:
        return None
    resolved_max = int(max_tokens if max_tokens is not None else settings.chunk_max_tokens)
    resolved_overlap = int(
        overlap_tokens if overlap_tokens is not None else settings.chunk_overlap_tokens
    )
    low, high = CHUNK_MAX_TOKENS_RANGE
    if not low <= resolved_max <= high:
        raise InvalidProcessingOptions("chunk_max_tokens_out_of_range")
    if not 0 <= resolved_overlap <= min(CHUNK_OVERLAP_TOKENS_MAX, resolved_max // 2):
        raise InvalidProcessingOptions("chunk_overlap_tokens_out_of_range")
    return {"max_tokens": resolved_max, "overlap_tokens": resolved_overlap}


def resolve_chunking(options: dict | None) -> ChunkingOptions:
    """Effective chunking for a version: its own options, else global settings."""

    chunking = (options or {}).get("chunking") if isinstance(options, dict) else None
    if not isinstance(chunking, dict):
        return ChunkingOptions(settings.chunk_max_tokens, settings.chunk_overlap_tokens)
    try:
        payload = validate_chunking(
            chunking.get("max_tokens"), chunking.get("overlap_tokens")
        )
    except (InvalidProcessingOptions, TypeError, ValueError):
        return ChunkingOptions(settings.chunk_max_tokens, settings.chunk_overlap_tokens)
    if payload is None:
        return ChunkingOptions(settings.chunk_max_tokens, settings.chunk_overlap_tokens)
    return ChunkingOptions(payload["max_tokens"], payload["overlap_tokens"])


def validate_cleaning(
    remove_repeated_edges: bool | None, keep_hashes: list[str] | None
) -> dict | None:
    """Return the cleaning option payload for a request, or None when unset."""

    if remove_repeated_edges is None and keep_hashes is None:
        return None
    hashes: list[str] = []
    for value in keep_hashes or []:
        digest = str(value or "").strip().lower()
        if not _HASH_RE.match(digest):
            raise InvalidProcessingOptions("invalid_keep_hash")
        if digest not in hashes:
            hashes.append(digest)
    if len(hashes) > MAX_KEEP_HASHES:
        raise InvalidProcessingOptions("too_many_keep_hashes")
    return {
        "remove_repeated_edges": True if remove_repeated_edges is None else bool(remove_repeated_edges),
        "keep_hashes": sorted(hashes),
    }


def merge_cleaning(
    existing: dict | None, remove_repeated_edges: bool | None, keep_hashes: list[str] | None
) -> dict | None:
    """Partial update of a version's cleaning rules: only the fields the owner
    sent change, the rest carries over (a rule toggle never drops the blocks
    kept earlier). ``None`` when nothing was sent."""

    requested = validate_cleaning(remove_repeated_edges, keep_hashes)
    if requested is None:
        return None
    current = resolve_cleaning({"cleaning": existing} if isinstance(existing, dict) else None)
    return {
        "remove_repeated_edges": (
            requested["remove_repeated_edges"]
            if remove_repeated_edges is not None
            else current.remove_repeated_edges
        ),
        "keep_hashes": (
            requested["keep_hashes"] if keep_hashes is not None else sorted(current.keep_hashes)
        ),
    }


def resolve_cleaning(options: dict | None) -> CleaningOptions:
    """Effective cleaning for a version: its own options, else the defaults."""

    cleaning = (options or {}).get("cleaning") if isinstance(options, dict) else None
    if not isinstance(cleaning, dict):
        return CleaningOptions()
    try:
        payload = validate_cleaning(
            cleaning.get("remove_repeated_edges"), list(cleaning.get("keep_hashes") or [])
        )
    except (InvalidProcessingOptions, TypeError, ValueError):
        return CleaningOptions()
    if payload is None:
        return CleaningOptions()
    return CleaningOptions(
        remove_repeated_edges=bool(payload["remove_repeated_edges"]),
        keep_hashes=frozenset(payload["keep_hashes"]),
    )


def cleaning_fingerprint(options: dict | None) -> str | None:
    """Stable identity of non-default cleaning so parse identity changes with it."""

    cleaning = resolve_cleaning(options)
    if cleaning == CleaningOptions():
        return None
    payload = json.dumps(cleaning.as_options(), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def summarize_processing_options(options: dict | None) -> dict:
    """Version-list summary: chunking, cleaning and correction count, never the texts."""

    if not isinstance(options, dict):
        return {}
    summary: dict = {}
    chunking = options.get("chunking")
    if isinstance(chunking, dict):
        summary["chunking"] = {
            "max_tokens": chunking.get("max_tokens"),
            "overlap_tokens": chunking.get("overlap_tokens"),
        }
    cleaning = options.get("cleaning")
    if isinstance(cleaning, dict):
        resolved = resolve_cleaning(options)
        summary["cleaning"] = {
            "remove_repeated_edges": resolved.remove_repeated_edges,
            "keep_count": len(resolved.keep_hashes),
        }
    corrections = options.get("corrections")
    summary["correction_count"] = len(corrections) if isinstance(corrections, list) else 0
    derived = options.get("derived_from_version_id")
    if derived:
        summary["derived_from_version_id"] = str(derived)
    return summary


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def resolve_corrections(options: dict | None) -> dict[str, str]:
    """Map original chunk content hash -> corrected content (last write wins)."""

    items = (options or {}).get("corrections") if isinstance(options, dict) else None
    if not isinstance(items, list):
        return {}
    corrections: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        original = str(item.get("content_hash") or "")
        replacement = str(item.get("content") or "")
        if original and replacement.strip():
            corrections[original] = replacement
    return corrections


def merge_corrections(existing: dict | None, new_items: list[dict]) -> list[dict]:
    """Append corrections, replacing earlier ones that target the same chunk."""

    merged: dict[str, dict] = {}
    for item in list((existing or {}).get("corrections") or []) + list(new_items):
        if not isinstance(item, dict):
            continue
        key = str(item.get("content_hash") or "")
        if not key:
            continue
        merged[key] = {
            "content_hash": key,
            "content": str(item.get("content") or ""),
            "seq": item.get("seq"),
        }
    if len(merged) > MAX_CORRECTIONS_PER_VERSION:
        raise InvalidProcessingOptions("too_many_corrections")
    return list(merged.values())


def corrections_fingerprint(options: dict | None) -> str | None:
    """Stable identity of the corrections so approvals bind to corrected text."""

    corrections = resolve_corrections(options)
    if not corrections:
        return None
    payload = json.dumps(sorted(corrections.items()), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def apply_corrections(
    drafts: list[ChunkDraft], corrections: dict[str, str]
) -> CorrectionReport:
    """Replace draft content in place for every chunk whose original hash matches.

    Provenance spans keep pointing at the source location the correction was
    made for; ``metadata["correction"]`` records that the text no longer equals
    the parsed source so previews can label it.
    """

    if not corrections:
        return CorrectionReport(applied=0, unapplied=0, applied_hashes=())
    applied: list[str] = []
    for draft in drafts:
        original = content_hash(draft.content)
        replacement = corrections.get(original)
        if replacement is None:
            continue
        # A later correction may target text that an earlier correction
        # produced (the owner edited the corrected preview again). Follow the
        # chain, never revisiting a hash so a cycle cannot loop.
        seen = {original}
        current = original
        while replacement is not None:
            applied.append(current)
            draft.content = replacement
            current = content_hash(replacement)
            if current in seen:
                break
            seen.add(current)
            replacement = corrections.get(current)
        draft.token_count = estimate_tokens(draft.content)
        draft.metadata = {
            **dict(draft.metadata or {}),
            "correction": {"original_hash": original, "applied": True},
        }
    unapplied = len(set(corrections) - set(applied))
    return CorrectionReport(
        applied=len(set(applied)), unapplied=unapplied, applied_hashes=tuple(dict.fromkeys(applied))
    )
