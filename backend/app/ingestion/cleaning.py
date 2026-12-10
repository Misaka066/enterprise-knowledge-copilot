"""Deterministic document cleaning without persisting removed source text.

Cleaning is governed per version through ``processing_options.cleaning``
(I-03): the owner can switch the repeated page-edge rule off or keep specific
blocks the rule would remove. The persisted report only ever carries hashes,
counts and locations; the owner-only preview (:func:`preview_cleaning`) is
computed on demand from the stored file and returns redacted snippets so a
rule change can be judged before a controlled re-parse.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import hashlib
import re
import unicodedata

from app.ingestion.base import ParsedDocument

_SPACE_RE = re.compile(r"\s+")
# Page headers/footers are short. A repeated block longer than this is body
# text (e.g. a scope paragraph restated on every page) and must be kept.
_MAX_EDGE_CHARS = 160
_MIN_EDGE_CHARS = 4
_MIN_REPEATED_PAGES = 2
_REPEATED_PAGE_RATIO = 0.5
CLEANING_POLICY_VERSION = "cleaning-v3"
MAX_KEEP_HASHES = 200


@dataclass(frozen=True)
class CleaningOptions:
    remove_repeated_edges: bool = True
    keep_hashes: frozenset[str] = frozenset()

    def as_options(self) -> dict:
        return {
            "remove_repeated_edges": self.remove_repeated_edges,
            "keep_hashes": sorted(self.keep_hashes),
        }


@dataclass(frozen=True)
class RemovedBlock:
    """Location of one removed block; ``text`` is only filled by the preview."""

    hash: str
    page: int
    block_index: int
    heading_path: str
    chars: int
    text: str = ""

    def as_metadata(self) -> dict:
        return {
            "hash": self.hash,
            "page": self.page,
            "block_index": self.block_index,
            "heading_path": self.heading_path,
            "chars": self.chars,
        }


@dataclass(frozen=True)
class CleaningReport:
    normalized_text_hash: str
    removed_repeated_blocks: int
    removed_hashes: tuple[str, ...]
    removed_pages: tuple[int, ...]
    repeated_block_ratio: float
    protected_pages: tuple[int, ...] = ()
    removed_blocks: tuple[RemovedBlock, ...] = ()
    kept_by_owner: tuple[str, ...] = ()
    options: CleaningOptions = field(default_factory=CleaningOptions)
    # Blocks the rule matched but that stay (owner-kept hash or rule off);
    # only the preview fills them so an owner can revoke a keep. They are
    # not persisted.
    exempt_blocks: tuple[RemovedBlock, ...] = ()

    def as_metadata(self) -> dict:
        return {
            "policy_version": CLEANING_POLICY_VERSION,
            "normalized_text_hash": self.normalized_text_hash,
            "removed_repeated_blocks": self.removed_repeated_blocks,
            "removed_hashes": list(self.removed_hashes),
            "removed_pages": list(self.removed_pages),
            "protected_pages": list(self.protected_pages),
            "repeated_block_ratio": self.repeated_block_ratio,
            "removed_blocks": [block.as_metadata() for block in self.removed_blocks],
            "kept_by_owner": list(self.kept_by_owner),
            "options": self.options.as_options(),
        }


def normalize_text(text: str) -> str:
    value = unicodedata.normalize("NFKC", text or "").casefold()
    return _SPACE_RE.sub(" ", value).strip()


def block_hash(text: str) -> str:
    """Hash of the normalized block text; the key owners use to keep a block."""

    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _RemovalPlan:
    normalized: list[str]
    remove_indexes: set[int]
    protected_pages: set[int]
    kept_by_owner: set[str]
    # Edge blocks the default rule would have removed but the owner exempted
    # (kept hash or rule switched off): they are boilerplate by design and
    # must not count as duplicated content in the quality gate.
    exempt_indexes: set[int]


def _plan_removals(parsed: ParsedDocument, options: CleaningOptions) -> _RemovalPlan:
    """Decide which block indexes the edge rule removes under ``options``."""

    page_blocks: dict[int, list[int]] = {}
    normalized: list[str] = []
    for index, block in enumerate(parsed.blocks):
        normalized.append(normalize_text(block.text))
        if block.page > 0:
            page_blocks.setdefault(block.page, []).append(index)

    edge_pages: dict[str, set[int]] = {}
    edge_indexes: dict[str, list[int]] = {}
    for page, indexes in page_blocks.items():
        candidates = set(indexes[:2] + indexes[-2:])
        for index in candidates:
            # Tables, code, images and other structured blocks are never
            # page-edge boilerplate even when they repeat.
            if parsed.blocks[index].block_type != "text":
                continue
            value = normalized[index]
            if not _MIN_EDGE_CHARS <= len(value) <= _MAX_EDGE_CHARS:
                continue
            edge_pages.setdefault(value, set()).add(page)
            edge_indexes.setdefault(value, []).append(index)

    page_total = len(page_blocks)
    repeated_edges = {
        value
        for value, pages in edge_pages.items()
        if len(pages) >= _MIN_REPEATED_PAGES
        and len(pages) / page_total >= _REPEATED_PAGE_RATIO
    }
    kept_by_owner: set[str] = set()
    remove_indexes: set[int] = set()
    exempt_indexes: set[int] = set()
    for value in repeated_edges:
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        indexes = edge_indexes.get(value, [])
        if not options.remove_repeated_edges:
            exempt_indexes.update(indexes)
            continue
        if digest in options.keep_hashes:
            kept_by_owner.add(digest)
            exempt_indexes.update(indexes)
            continue
        remove_indexes.update(indexes)
    protected_pages: set[int] = set()
    for page, indexes in page_blocks.items():
        content_indexes = [index for index in indexes if normalized[index]]
        if content_indexes and all(index in remove_indexes for index in content_indexes):
            remove_indexes.difference_update(content_indexes)
            protected_pages.add(page)
    return _RemovalPlan(normalized, remove_indexes, protected_pages, kept_by_owner, exempt_indexes)


def _report(
    parsed: ParsedDocument,
    plan: _RemovalPlan,
    options: CleaningOptions,
    *,
    with_text: bool,
) -> CleaningReport:
    normalized = plan.normalized
    remove_indexes = plan.remove_indexes

    def located(index: int) -> RemovedBlock:
        return RemovedBlock(
            hash=hashlib.sha256(normalized[index].encode("utf-8")).hexdigest(),
            page=int(parsed.blocks[index].page or 0),
            block_index=index,
            heading_path=" > ".join(parsed.blocks[index].heading_path or []),
            chars=len(parsed.blocks[index].text),
            text=parsed.blocks[index].text if with_text else "",
        )

    removed_blocks = tuple(located(index) for index in sorted(remove_indexes))
    exempt_blocks = (
        tuple(located(index) for index in sorted(plan.exempt_indexes)) if with_text else ()
    )
    remaining = [
        normalized[index]
        for index, block in enumerate(parsed.blocks)
        if index not in remove_indexes and block.text.strip()
    ]
    # The repetition ratio measures duplicated body text; boilerplate the
    # owner deliberately kept is excluded so keeping a header cannot fail
    # the version for "duplicate content".
    measured = [
        normalized[index]
        for index, block in enumerate(parsed.blocks)
        if index not in remove_indexes and index not in plan.exempt_indexes and block.text.strip()
    ]
    counts = Counter(measured)
    repeated_count = sum(count - 1 for count in counts.values() if count > 1)
    repeated_ratio = repeated_count / max(1, len(measured))
    normalized_document = "\n".join(remaining)
    return CleaningReport(
        normalized_text_hash=hashlib.sha256(normalized_document.encode("utf-8")).hexdigest(),
        removed_repeated_blocks=len(remove_indexes),
        removed_hashes=tuple(sorted({block.hash for block in removed_blocks})),
        removed_pages=tuple(sorted({block.page for block in removed_blocks if block.page > 0})),
        repeated_block_ratio=round(repeated_ratio, 6),
        protected_pages=tuple(sorted(plan.protected_pages)),
        removed_blocks=removed_blocks,
        kept_by_owner=tuple(sorted(plan.kept_by_owner)),
        options=options,
        exempt_blocks=exempt_blocks,
    )


def clean_parsed_document(
    parsed: ParsedDocument, options: CleaningOptions | None = None
) -> CleaningReport:
    """Remove repeated page-edge boilerplate and calculate exact text repetition.

    A page-edge block is boilerplate only when the same normalized text sits at
    the edge of at least two distinct pages and of at least half of all pages.
    Repeats within one page do not count, a page is never emptied by this
    rule, non-text blocks are never removed, and a block whose hash the owner
    listed in ``keep_hashes`` stays. Only hashes, counts and locations of
    removed content are returned; the removed source text never enters
    metadata or logs.
    """

    options = options or CleaningOptions()
    plan = _plan_removals(parsed, options)
    report = _report(parsed, plan, options, with_text=False)
    if plan.remove_indexes:
        parsed.blocks = [
            block for index, block in enumerate(parsed.blocks) if index not in plan.remove_indexes
        ]
    return report


def preview_cleaning(
    parsed: ParsedDocument, options: CleaningOptions | None = None
) -> CleaningReport:
    """Same decision as :func:`clean_parsed_document` without mutating ``parsed``.

    ``removed_blocks[*].text`` and ``exempt_blocks[*].text`` carry the source
    text so an owner can judge the rule; callers must redact it before it
    leaves the process.
    """

    options = options or CleaningOptions()
    return _report(parsed, _plan_removals(parsed, options), options, with_text=True)
