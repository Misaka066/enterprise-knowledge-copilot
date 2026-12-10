"""Business applicability of documents (I-07).

A document is *served* on a given day when the day lies inside its inclusive
``effective_from`` / ``effective_until`` period (either bound may be open)
and no document that supersedes it has taken effect with a current version.
"Uploaded later" never implies authority: replacement is an explicit owner
decision, and a successor that has not yet taken effect leaves the old rule
in service until its own first day. Once replaced, the old rule stays retired
even if the successor later lapses or is itself replaced: a lapsed successor
never silently brings the old rule back (an owner who wants that clears the
link).
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, exists, or_
from sqlalchemy.orm import aliased

from app.models.document import Document

# Same day boundary as app.observability.budget.shanghai_budget_date; kept
# local so the retrieval layer does not import the provider gateway.
SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")

APPLICABILITY_STATUSES = (
    "unspecified",
    "effective",
    "not_yet_effective",
    "expired",
    "superseded",
)


# An evaluation run pins the day it judges applicability on, so a baseline
# does not drift when a document's period ends between two runs.
_pinned_business_date: ContextVar[date | None] = ContextVar(
    "pinned_business_date", default=None
)


@contextmanager
def use_business_date(day: date) -> Iterator[date]:
    """Judge applicability on ``day`` for everything awaited inside."""

    token = _pinned_business_date.set(day)
    try:
        yield day
    finally:
        _pinned_business_date.reset(token)


def business_today(now: datetime | None = None) -> date:
    """The calendar day applicability is judged on: the same Asia/Shanghai day
    budgets use, so "today" means the same thing everywhere in the product.
    Inside :func:`use_business_date` it is the pinned day instead."""

    if now is None:
        pinned = _pinned_business_date.get()
        if pinned is not None:
            return pinned
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(SHANGHAI).date()


def _within_period(document, today: date):
    return and_(
        or_(document.effective_from.is_(None), document.effective_from <= today),
        or_(document.effective_until.is_(None), document.effective_until >= today),
    )


def _started(document, today: date):
    return or_(document.effective_from.is_(None), document.effective_from <= today)


def superseded_condition(today: date):
    """``Document`` is replaced by a successor that has taken effect and has a
    version to serve; the successor's own end date does not matter."""

    successor = aliased(Document)
    return exists().where(
        successor.supersedes_document_id == Document.id,
        successor.current_version_id.isnot(None),
        _started(successor, today),
    )


def applicable_condition(today: date | None = None):
    """SQL filter for documents that may be served today."""

    day = today or business_today()
    return and_(_within_period(Document, day), ~superseded_condition(day))


@dataclass(frozen=True)
class Applicability:
    status: str
    effective_from: date | None
    effective_until: date | None
    superseded_by_document_id: uuid.UUID | None = None
    note: str = ""

    @property
    def served(self) -> bool:
        return self.status in {"unspecified", "effective"}


def has_started(document: Document, today: date) -> bool:
    return document.effective_from is None or today >= document.effective_from


def describe_applicability(
    document: Document,
    *,
    today: date | None = None,
    superseded_by: Document | None = None,
) -> Applicability:
    """Python-side mirror of :func:`applicable_condition` for API output.

    ``superseded_by`` is the successor row the caller already looked up; it
    only counts once it has taken effect and has a current version.
    """

    day = today or business_today()
    successor_id = None
    if (
        superseded_by is not None
        and superseded_by.current_version_id is not None
        and has_started(superseded_by, day)
    ):
        successor_id = superseded_by.id
    if successor_id is not None:
        status = "superseded"
    elif document.effective_from is not None and day < document.effective_from:
        status = "not_yet_effective"
    elif document.effective_until is not None and day > document.effective_until:
        status = "expired"
    elif document.effective_from is not None or document.effective_until is not None:
        status = "effective"
    else:
        status = "unspecified"
    return Applicability(
        status=status,
        effective_from=document.effective_from,
        effective_until=document.effective_until,
        superseded_by_document_id=successor_id,
        note=document.applicability_note or "",
    )


# Matter keys: filenames that differ only by a year, a date or a version mark
# ("报销制度2025.pdf", "报销制度（2026修订）.docx", "报销制度v2.pdf") probably
# state the same rule. Plain sequence numbers ("会议纪要1", "会议纪要2") are
# kept, because they usually name different items rather than versions.
_EXTENSION = re.compile(r"\.[a-z0-9]{1,5}$")
# Marks that distinguish editions of one matter, never the matter itself. Each
# ASCII mark must stand as its own token (so "IPv4", "copyright", "GB2019" and
# "ISO 20000" keep their meaning). Full dates (2026-09-01, 20260901, 2026年9月)
# and fiscal years (2026年度) are left in: they usually name different
# instances of a series (weekly reports, minutes, annual budgets), not editions.
_VERSION_MARKS = re.compile(
    r"(?<![0-9a-z])(?:19|20)\d{2}"
    r"(?![0-9a-z])(?!\s*年度)(?!\s*[-./年]\s*\d{1,2}\s*[-./月])"
    r"\s*(?:年版|年)?"
    r"|(?<![0-9a-z])(?:v|ver|version|rev)\s*\d+(?:\.\d+)*(?![0-9a-z])"
    r"|(?<![0-9a-z])(?:final|draft|copy)(?![0-9a-z])"
    r"|第?[0-9一二三四五六七八九十]+版"
    r"|修订版?|修正版?|最新版?|新版|旧版|草案|征求意见稿|试行|暂行|正式版|定稿|终稿|副本"
)
_CJK = re.compile(r"[\u3400-\u9fff]")
_SEPARATORS = re.compile(r"[\s_\-—–·.,，、:：;；()（）\[\]【】《》<>「」'\"“”‘’]+")


def _matter_text(filename: str | None) -> str:
    text = unicodedata.normalize("NFKC", filename or "").strip().lower()
    text = _EXTENSION.sub("", text)
    return _VERSION_MARKS.sub(" ", text)


def matter_key(filename: str | None) -> str | None:
    """A normalised filename for spotting documents about the same matter, or
    ``None`` when too little is left to compare."""

    text = _SEPARATORS.sub("", _matter_text(filename))
    # Too short a remainder ("通知", "memo") matches unrelated documents.
    minimum = 3 if _CJK.search(text) else 4
    return text if len(text) >= minimum else None


def matter_anchor(filename: str | None) -> str | None:
    """A short literal every filename with the same :func:`matter_key` very
    likely contains, so candidates can be prefiltered in SQL: the head of the
    longest token (3 CJK / 4 other characters). ``None`` when there is no key.

    Best effort: a variant written with full-width letters or split inside
    that head is not found, and simply gets no hint.
    """

    if matter_key(filename) is None:
        return None
    tokens = [token for token in _SEPARATORS.split(_matter_text(filename)) if token]
    longest = max(tokens, key=len)
    return longest[: 3 if _CJK.search(longest[:3]) else 4]


# A stem shared by more served documents than this is a series (reports,
# minutes, per-region copies), not competing editions of one matter: listing
# every member would be noise, so such a group gets no hint at all.
MAX_CONFLICT_GROUP = 6


def possible_conflicts(
    documents: list[tuple[uuid.UUID, uuid.UUID, str]],
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Group served documents ``(id, knowledge_base_id, filename)`` that look
    like versions of one matter with no replacement link between them.

    The caller passes only documents served today, so a pair already linked by
    a started replacement never appears here. This is a presentation hint: it
    never filters retrieval and never decides which document is right.
    """

    groups: dict[tuple[uuid.UUID, str], list[uuid.UUID]] = {}
    for document_id, knowledge_base_id, filename in documents:
        key = matter_key(filename)
        if key is not None:
            groups.setdefault((knowledge_base_id, key), []).append(document_id)
    conflicts: dict[uuid.UUID, list[uuid.UUID]] = {}
    for members in groups.values():
        unique = list(dict.fromkeys(members))
        if not 2 <= len(unique) <= MAX_CONFLICT_GROUP:
            continue
        for document_id in unique:
            conflicts[document_id] = [other for other in unique if other != document_id]
    return conflicts
