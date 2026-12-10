"""Shared claim splitting for answer verification and evaluation scoring.

Production verification and offline evaluation must see the same claims, so
both import this module instead of keeping their own sentence regex. Answers
are split by line first and then by sentence punctuation inside each line, so
a line without closing punctuation is still one claim that needs its own
citation. Pure Markdown layout lines (headings, horizontal rules, code fences,
table header and separator rows, bare list markers) are not claims. A table
data row is one claim, and a citation in any of its cells counts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

LineKind = Literal[
    "blank", "heading", "rule", "fence", "marker", "table_header", "table_separator",
    "table_row", "code", "text",
]

TERMINATORS = "。！？!?；;"
CITATION_RE = re.compile(r"\[(\d+)\]")
# A citation written right after sentence punctuation (``。[1]``) belongs to the
# sentence before it.
_SEGMENT_RE = re.compile(
    rf"[^{TERMINATORS}]+(?:[{TERMINATORS}]+(?:\s*\[\d+\])*)?|[{TERMINATORS}]+(?:\s*\[\d+\])*"
)
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}(?:\s|$)")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_RULE_RE = re.compile(r"^\s{0,3}(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$")
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+•·]|\d{1,3}[.)、．]|[（(]\d{1,3}[)）])\s*")
_TABLE_SEPARATOR_CHARS = set("|:- \t")
MIN_CLAIM_CHARS = 2


@dataclass(frozen=True)
class ClaimSegment:
    """One checkable claim: its text without citation markers, and its source."""

    text: str
    raw: str
    line: int
    citation_values: tuple[int, ...]

    @property
    def citation_indexes(self) -> tuple[int, ...]:
        return tuple(dict.fromkeys(self.citation_values))


@dataclass
class AnswerLine:
    number: int
    raw: str
    kind: LineKind
    table: int | None = None
    segments: list[ClaimSegment] = field(default_factory=list)


def _is_table_separator(stripped: str) -> bool:
    return "|" in stripped and "---" in stripped and set(stripped) <= _TABLE_SEPARATOR_CHARS


def _is_bare_marker(stripped: str) -> bool:
    return bool(stripped) and not _LIST_PREFIX_RE.sub("", stripped, count=1).strip()


def _claim_text(raw: str) -> str:
    return CITATION_RE.sub("", raw).strip(" \t\r\n" + TERMINATORS)


def _long_enough(text: str) -> bool:
    return len(_LIST_PREFIX_RE.sub("", text, count=1).strip()) >= MIN_CLAIM_CHARS


def _segment(raw: str, number: int) -> ClaimSegment | None:
    text = _claim_text(raw)
    if not _long_enough(text):
        return None
    return ClaimSegment(
        text=text,
        raw=raw,
        line=number,
        citation_values=tuple(int(value) for value in CITATION_RE.findall(raw)),
    )


def _row_segment(raw: str, number: int) -> ClaimSegment | None:
    cells = [cell.strip() for cell in raw.strip().strip("|").split("|")]
    text = _claim_text(" | ".join(cell for cell in cells if cell))
    if not _long_enough(text):
        return None
    return ClaimSegment(
        text=text,
        raw=raw,
        line=number,
        citation_values=tuple(int(value) for value in CITATION_RE.findall(raw)),
    )


def split_answer_lines(answer: str) -> list[AnswerLine]:
    """Classify every answer line and attach the claims it contains."""

    raw_lines = (answer or "").split("\n")
    stripped = [line.strip() for line in raw_lines]
    separators = {index for index, value in enumerate(stripped) if _is_table_separator(value)}
    lines: list[AnswerLine] = []
    in_code = False
    table: int | None = None
    for index, raw in enumerate(raw_lines):
        value = stripped[index]
        line = AnswerLine(number=index + 1, raw=raw, kind="text")
        if _FENCE_RE.match(raw):
            in_code = not in_code
            line.kind = "fence"
            table = None
        elif in_code:
            line.kind = "code" if value else "blank"
            if value and (segment := _segment(value, line.number)):
                line.segments.append(segment)
        elif index + 1 in separators and "|" in value:
            table = index
            line.kind, line.table = "table_header", table
        elif index in separators:
            table = table if table is not None else index
            line.kind, line.table = "table_separator", table
        elif table is not None and "|" in value:
            line.kind, line.table = "table_row", table
            if segment := _row_segment(raw, line.number):
                line.segments.append(segment)
        else:
            table = None
            if not value:
                line.kind = "blank"
            elif _HEADING_RE.match(raw):
                line.kind = "heading"
            elif _RULE_RE.match(raw):
                line.kind = "rule"
            elif _is_bare_marker(value):
                line.kind = "marker"
            else:
                for part in _SEGMENT_RE.findall(raw):
                    if segment := _segment(part, line.number):
                        line.segments.append(segment)
        lines.append(line)
    return lines


def split_claim_segments(answer: str) -> list[ClaimSegment]:
    """Return every claim in answer order; the one splitter for all callers."""

    return [segment for line in split_answer_lines(answer) for segment in line.segments]


def split_claim_texts(answer: str) -> list[str]:
    return [segment.text for segment in split_claim_segments(answer)]
