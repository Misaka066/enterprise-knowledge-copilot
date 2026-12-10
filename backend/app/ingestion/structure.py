"""Deterministic structural integrity checks with locatable findings (I-02).

The quality gate in :mod:`app.ingestion.quality` answers "is this parse
healthy overall". These checks answer "where might the extracted text no
longer match the source": ragged table rows, numbering gaps that indicate a
dropped paragraph, brackets or quotes left open by a reading-order error, a
sentence cut off at a block boundary, heading levels that skip, pages without
any text. Every finding carries a location (page, block index, heading path,
source_ref, character span of the normalized full text) and a short
machine-readable detail. Findings never contain source text: proofreading
happens in the paged preview, which is permission-controlled.

Everything here is pure and free of I/O; the character spans follow the
chunker's normalized full text (blocks joined by a blank line) so a finding can
be mapped onto whatever chunking a version uses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re

from app.ingestion.base import Block, ParsedDocument
from app.ingestion.chunker import is_placeholder_image

STRUCTURE_POLICY_VERSION = "structure-v1"
MAX_FINDINGS = 200
_BLOCK_SEP = "\n\n"

# Codes are stable identifiers; the frontend maps them to labels.
TABLE_RAGGED_ROWS = "table_ragged_rows"
TABLE_EMPTY_HEADER = "table_empty_header"
TABLE_ROW_COUNT_MISMATCH = "table_row_count_mismatch"
LIST_NUMBERING_GAP = "list_numbering_gap"
UNBALANCED_BRACKETS = "unbalanced_brackets"
SENTENCE_CUT_OFF = "sentence_cut_off"
HEADING_DEPTH_JUMP = "heading_depth_jump"
EMPTY_PAGE = "empty_page"


_CODE_FENCE = "```"
_TABLE_SEP_ROW = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")
_HTML_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_HTML_CELL = re.compile(r"<t[dh]\b([^>]*)>", re.IGNORECASE)
_HTML_COLSPAN = re.compile(r"colspan\s*=\s*[\"']?(\d+)", re.IGNORECASE)
# "3.5 万元" is a decimal, not item 3, and "5.1 采购流程" is hierarchical
# numbering we do not track: a digit right after the separator disqualifies.
# The separator is captured because "1. 2. 3." and the "1) 2)" sub-items
# nested in them are different sequences.
_ARABIC_ITEM = re.compile(r"^\s*(\d{1,3})\s*([.、．)）])\s*(?!\d)\S")
_PAREN_ITEM = re.compile(r"^\s*[（(]\s*(\d{1,3})\s*[)）]\s*\S")
# List markers like "3）" or "b)" open nothing; strip them before counting.
_LEADING_MARKER = re.compile(r"^\s*(?:\d{1,3}|[A-Za-z]|[一二三四五六七八九十]{1,3})\s*[)）]")
_ESCAPED_PIPE = "\\|"
_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"
_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
# "第十条 …" is a clause heading; "第十条规定的情形" inside prose is a
# cross-reference, so the unit must be followed by whitespace, punctuation
# or the end of the line. Chapters, sections and articles are numbered
# independently (第二章 follows 第三条 in every regulation), so the unit
# is part of the sequence key.
_CN_ITEM = re.compile(
    r"^\s*(?:第([一二三四五六七八九十]{1,3})([条章节])(?=\s|$|[：:、，,。；;（(])|([一二三四五六七八九十]{1,3})\s*[、.．)）])\s*"
)
_CN_UNIT_STYLES = {"章": "cn_chapter", "节": "cn_section", "条": "cn_article"}
_CN_PAREN_ITEM = re.compile(r"^\s*[（(]\s*([一二三四五六七八九十]{1,3})\s*[)）]\s*\S")

# How strong a finding is as evidence that extraction lost or misaligned
# content. Only ``loss`` findings may change the quality status; ``hint``
# findings mark a place worth proofreading.
EVIDENCE_LOSS = "loss"
EVIDENCE_HINT = "hint"
# Parsers whose table text is the author's own source: a ragged row there is
# an authoring quirk, never a sign that extraction dropped a cell.
_AUTHORED_TABLE_PARSERS = frozenset({"native_markdown", "native_text"})

_BRACKET_PAIRS = {
    "（": "）",
    "(": ")",
    "「": "」",
    "『": "』",
    "【": "】",
    "《": "》",
    "〈": "〉",
    "[": "]",
    "{": "}",
}
_CLOSERS = {close: open_ for open_, close in _BRACKET_PAIRS.items()}
_SYMMETRIC_QUOTES = {"“": "”", "‘": "’"}

# A block whose last meaningful character is one of these is not a finished
# sentence: a negation, a conditional, a connective or a particle awaiting the
# rest of the clause. Terminal punctuation is not required in Chinese
# headings or list cells, so only these dangling tokens are flagged.
_DANGLING_TOKENS = (
    "不得",
    "不能",
    "不应",
    "不可",
    "不",
    "未",
    "非",
    "除非",
    "除",
    "如果",
    "若",
    "但是",
    "但",
    "并且",
    "且",
    "或者",
    "或",
    "以及",
    "及",
    "和",
    "与",
    "的",
    "之",
    "为",
    "于",
    "在",
    "由",
    "对",
    "将",
    "被",
    "把",
    "是",
    "应当",
    "应",
    "须",
    "必须",
    "可以",
    "可",
    "，",
    ",",
    "、",
    "：",
    ":",
    "；",
    ";",
)
_TERMINAL_PUNCTUATION = "。！？!?…”’\"'）)】」』》〉]}"


@dataclass(frozen=True)
class StructureFinding:
    code: str
    block_index: int
    page: int
    heading_path: str
    source_ref: str
    char_start: int
    char_end: int
    detail: dict = field(default_factory=dict)
    evidence: str = EVIDENCE_HINT

    def as_metadata(self) -> dict:
        return {
            "code": self.code,
            "block_index": self.block_index,
            "page": self.page,
            "heading_path": self.heading_path,
            "source_ref": self.source_ref,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "detail": dict(self.detail),
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class StructureReport:
    findings: tuple[StructureFinding, ...]
    truncated: bool = False

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(finding.code for finding in self.findings))

    @property
    def loss_codes(self) -> tuple[str, ...]:
        """Codes of findings that are evidence of lost content."""

        return tuple(
            dict.fromkeys(
                finding.code for finding in self.findings if finding.evidence == EVIDENCE_LOSS
            )
        )

    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for finding in self.findings:
            counts[finding.code] = counts.get(finding.code, 0) + 1
        return counts

    def as_metadata(self) -> dict:
        return {
            "policy_version": STRUCTURE_POLICY_VERSION,
            "counts": self.counts(),
            "truncated": self.truncated,
            "findings": [finding.as_metadata() for finding in self.findings],
        }


def block_spans(parsed: ParsedDocument) -> list[tuple[int, int]]:
    """Character span of every block in the chunker's normalized full text."""

    spans: list[tuple[int, int]] = []
    offset = 0
    kept = [index for index, block in enumerate(parsed.blocks) if not is_placeholder_image(block)]
    last = kept[-1] if kept else -1
    for index, block in enumerate(parsed.blocks):
        if is_placeholder_image(block):
            # Folded into the neighbouring text by the chunker: no own span.
            spans.append((offset, offset))
            continue
        spans.append((offset, offset + len(block.text)))
        offset += len(block.text)
        if index != last:
            offset += len(_BLOCK_SEP)
    return spans


def _table_rows(text: str) -> list[list[str]]:
    if _HTML_ROW.search(text):
        return _html_table_rows(text)
    rows: list[list[str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or "|" not in stripped:
            continue
        if _TABLE_SEP_ROW.match(stripped):
            continue
        inner = stripped.replace(_ESCAPED_PIPE, "\x00")
        if inner.startswith("|"):
            inner = inner[1:]
        if inner.endswith("|"):
            inner = inner[:-1]
        rows.append([cell.replace("\x00", "|").strip() for cell in inner.split("|")])
    return rows


def _html_table_rows(text: str) -> list[list[str]]:
    """Row shapes of an HTML table (MinerU emits ``table_body`` as HTML); a
    cell with ``colspan`` counts as the columns it covers."""

    rows: list[list[str]] = []
    for row_match in _HTML_ROW.finditer(text):
        cells: list[str] = []
        for cell_match in _HTML_CELL.finditer(row_match.group(1)):
            span_match = _HTML_COLSPAN.search(cell_match.group(1))
            span = max(1, int(span_match.group(1))) if span_match else 1
            cells.append("x")
            cells.extend("" for _ in range(span - 1))
        if cells:
            rows.append(cells)
    return rows


def _rows_from_cells(cells: list) -> list[list[str]] | None:
    """Row shape from parser cell metadata (docx, PDF): exact even when a cell
    contains a pipe. Spans count as the columns they cover."""

    by_row: dict[int, list[tuple[int, str, int]]] = {}
    for cell in cells:
        if not isinstance(cell, dict) or not isinstance(cell.get("row"), int):
            continue
        by_row.setdefault(cell["row"], []).append(
            (int(cell.get("column") or 0), str(cell.get("text") or ""), max(1, int(cell.get("column_span") or 1)))
        )
    if not by_row:
        return None
    rows: list[list[str]] = []
    for row_index in sorted(by_row):
        values: list[str] = []
        for _, text, span in sorted(by_row[row_index]):
            values.append(text)
            values.extend("" for _ in range(span - 1))
        rows.append(values)
    return rows


def _check_table(block: Block, parser_name: str = "") -> list[tuple[str, dict]]:
    metadata = block.metadata if isinstance(block.metadata, dict) else {}
    cells = metadata.get("cells")
    rows = _rows_from_cells(cells) if isinstance(cells, list) and cells else None
    text_rows = _table_rows(block.text)
    if rows is None:
        rows = text_rows
    if not rows:
        return []
    findings: list[tuple[str, dict]] = []
    header = rows[0]
    if not any(header):
        findings.append((TABLE_EMPTY_HEADER, {"columns": len(header)}))
    widths = [len(row) for row in rows]
    raw_widths = metadata.get("row_widths")
    if (
        rows is text_rows
        and isinstance(raw_widths, list)
        and raw_widths
        and all(isinstance(value, int) for value in raw_widths)
    ):
        # Extractors pad rows before rendering markdown; the shape they
        # actually returned is the evidence.
        widths = [int(value) for value in raw_widths]
    width = widths[0]
    # In an authored markdown table a row with fewer cells is legal (GFM
    # fills the missing trailing cells); only extra cells, which renderers
    # drop, are a problem there. Extracted tables must be rectangular.
    authored = parser_name in _AUTHORED_TABLE_PARSERS
    ragged = [
        {"row": row_index, "cells": cells_in_row}
        for row_index, cells_in_row in enumerate(widths[1:], start=1)
        if (cells_in_row > width if authored else cells_in_row != width)
    ]
    if ragged:
        findings.append(
            (
                TABLE_RAGGED_ROWS,
                {"header_columns": width, "rows": ragged[:20], "ragged_rows": len(ragged)},
            )
        )
    declared = metadata.get("row_count")
    if isinstance(declared, int) and isinstance(cells, list) and cells:
        present = {cell.get("row") for cell in cells if isinstance(cell, dict)}
        # A segmented table repeats the header; every row this segment
        # declares must also appear in its text.
        if len(text_rows) < len(present):
            findings.append(
                (
                    TABLE_ROW_COUNT_MISMATCH,
                    {"declared_rows": len(present), "text_rows": len(text_rows)},
                )
            )
    return findings


def _line_number(line: str) -> tuple[str, int] | None:
    line = line.strip()
    if not line:
        return None
    if line[0] in _CIRCLED:
        return ("circled", _CIRCLED.index(line[0]) + 1)
    match = _ARABIC_ITEM.match(line)
    if match:
        style = "arabic_paren" if match.group(2) in ")）" else "arabic"
        return (style, int(match.group(1)))
    match = _PAREN_ITEM.match(line)
    if match:
        return ("paren", int(match.group(1)))
    match = _CN_PAREN_ITEM.match(line)
    if match:
        value = _chinese_number(match.group(1))
        return ("cn_paren", value) if value else None
    match = _CN_ITEM.match(line)
    if match:
        if match.group(1):
            value = _chinese_number(match.group(1))
            style = _CN_UNIT_STYLES[match.group(2)]
        else:
            value = _chinese_number(match.group(3) or "")
            style = "cn"
        return (style, value) if value else None
    return None


def _item_numbers(text: str) -> list[tuple[str, int]]:
    """Numbered items in a block, in order: a parser may keep a whole list in
    one block, so every line counts, not just the first."""

    numbers: list[tuple[str, int]] = []
    for line in text.splitlines():
        item = _line_number(line)
        if item is not None:
            numbers.append(item)
    return numbers


def _chinese_number(token: str) -> int:
    if token == "十":
        return 10
    if len(token) == 1:
        return _CN_DIGITS.get(token, 0)
    if len(token) == 2 and token[0] == "十":
        return 10 + _CN_DIGITS.get(token[1], 0)
    if len(token) == 2 and token[1] == "十":
        return _CN_DIGITS.get(token[0], 0) * 10
    if len(token) == 3 and token[1] == "十":
        return _CN_DIGITS.get(token[0], 0) * 10 + _CN_DIGITS.get(token[2], 0)
    return 0


def _check_brackets(text: str) -> dict | None:
    if _CODE_FENCE in text:
        return None
    text = "\n".join(_LEADING_MARKER.sub("", line, count=1) for line in text.splitlines())
    stack: list[str] = []
    unmatched_closers = 0
    for char in text:
        if char in _BRACKET_PAIRS:
            stack.append(char)
        elif char in _CLOSERS:
            if stack and stack[-1] == _CLOSERS[char]:
                stack.pop()
            else:
                unmatched_closers += 1
    quote_imbalance = {
        open_: text.count(open_) - text.count(close)
        for open_, close in _SYMMETRIC_QUOTES.items()
        if text.count(open_) != text.count(close)
    }
    if not stack and not unmatched_closers and not quote_imbalance:
        return None
    detail: dict = {}
    if stack:
        detail["unclosed"] = len(stack)
    if unmatched_closers:
        detail["unopened"] = unmatched_closers
    if quote_imbalance:
        detail["quotes"] = {key: value for key, value in quote_imbalance.items()}
    return detail


def _is_cut_off(block: Block, following: Block | None) -> dict | None:
    text = block.text.rstrip()
    if not text or _CODE_FENCE in text or len(text) < 12:
        return None
    if text[-1] in _TERMINAL_PUNCTUATION:
        return None
    last_line = text.rsplit("\n", 1)[-1]
    # "是否需要审批：是" is a form answer, not a cut sentence.
    for colon in ("：", ":"):
        if colon in last_line and len(last_line.rsplit(colon, 1)[-1].strip()) <= 4:
            return None
    for token in _DANGLING_TOKENS:
        if text.endswith(token):
            # A heading-like short block ending in a particle ("关于...的")
            # is not a cut sentence; require the block to look like prose.
            if len(text) < 20 and "\n" not in text and token in {"的", "之"}:
                return None
            return {
                "ending": token,
                "next_page": following.page if following is not None else None,
                "next_heading_differs": bool(
                    following is not None and following.heading_path != block.heading_path
                ),
            }
    return None


def check_structure(parsed: ParsedDocument, *, expected_pages: int = 0) -> StructureReport:
    """Run every structural check and return locatable findings."""

    spans = block_spans(parsed)
    findings: list[StructureFinding] = []
    parser_name = str(parsed.parser_name or "")

    def add(code: str, index: int, detail: dict, *, evidence: str = EVIDENCE_HINT) -> None:
        block = parsed.blocks[index]
        start, end = spans[index]
        findings.append(
            StructureFinding(
                code=code,
                block_index=index,
                page=int(block.page or 0),
                heading_path=" > ".join(block.heading_path or []),
                source_ref=block.source_ref or "",
                char_start=start,
                char_end=end,
                detail=detail,
                evidence=evidence,
            )
        )

    text_blocks = [(index, block) for index, block in enumerate(parsed.blocks) if (block.text or "").strip()]
    previous_depth: int | None = None
    previous_heading: list[str] | None = None
    # Numbered items are tracked per heading path and numbering style so an
    # unrelated list under another heading never produces a false gap.
    sequences: dict[tuple[str, str], int] = {}
    # A ragged or short table extracted from a PDF/docx/MinerU result lost
    # cells; in an authored markdown file the table text is the source.
    table_evidence = (
        EVIDENCE_HINT if parser_name in _AUTHORED_TABLE_PARSERS else EVIDENCE_LOSS
    )

    for position, (index, block) in enumerate(text_blocks):
        following = text_blocks[position + 1][1] if position + 1 < len(text_blocks) else None
        heading = list(block.heading_path or [])
        if previous_heading is not None and heading != previous_heading:
            depth = len(heading)
            if previous_depth is not None and depth > previous_depth + 1:
                add(
                    HEADING_DEPTH_JUMP,
                    index,
                    {"from_depth": previous_depth, "to_depth": depth},
                )
        if heading != previous_heading:
            previous_depth = len(heading)
            previous_heading = heading

        if block.block_type == "table":
            for code, detail in _check_table(block, parser_name):
                add(
                    code,
                    index,
                    detail,
                    evidence=table_evidence if code != TABLE_EMPTY_HEADER else EVIDENCE_HINT,
                )
            continue
        if block.block_type != "text":
            continue

        for style, number in _item_numbers(block.text):
            key = (" > ".join(heading), style)
            last = sequences.get(key)
            if last is not None and number > last + 1 and number - last <= 20:
                add(
                    LIST_NUMBERING_GAP,
                    index,
                    {"style": style, "expected": last + 1, "found": number},
                    evidence=EVIDENCE_LOSS,
                )
            sequences[key] = number

        brackets = _check_brackets(block.text)
        if brackets is not None:
            add(UNBALANCED_BRACKETS, index, brackets)

        cut = _is_cut_off(block, following)
        if cut is not None:
            add(SENTENCE_CUT_OFF, index, cut)

    pages_with_text = {int(block.page) for _, block in text_blocks if int(block.page or 0) > 0}
    # Only a known page count (PDF preflight / parser) can prove a page is
    # empty; inferring the total from the highest page seen would flag a
    # cover page in every fixture that starts later.
    if pages_with_text and expected_pages > 0:
        for page in range(1, expected_pages + 1):
            if page in pages_with_text:
                continue
            # No block to anchor to: locate the finding by page only.
            findings.append(
                StructureFinding(
                    code=EMPTY_PAGE,
                    block_index=-1,
                    page=page,
                    heading_path="",
                    source_ref="",
                    char_start=-1,
                    char_end=-1,
                    detail={},
                )
            )

    truncated = len(findings) > MAX_FINDINGS
    return StructureReport(findings=tuple(findings[:MAX_FINDINGS]), truncated=truncated)
