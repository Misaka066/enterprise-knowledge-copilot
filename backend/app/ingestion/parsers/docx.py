"""DOCX parser preserving paragraph, table and inline-image document order."""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass, field

from app.ingestion.base import Block, ParsedDocument

_TABLE_SEGMENT_CHARS = 420
IMAGE_PLACEHOLDER_TEXT = "[DOCX_IMAGE]"
# Screenshot-heavy versions are flagged for vision enrichment (Q-04). The
# warning never blocks publishing; it only surfaces in the quality report.
_VISION_RECOMMENDED_MIN_IMAGES = 5
_VISION_RECOMMENDED_RATIO = 0.3
_HEADING_MAX_CHARS = 40
_WEAK_HEADING_MAX_CHARS = 30
_SENTENCE_END_CHARS = set("。！？；!?;")
_LEAD_IN_END_CHARS = ("：", ":")
_CHINESE_NUMERAL = "零一二三四五六七八九十百〇两"
_HEADING_PATTERNS: tuple[tuple[re.Pattern[str], int | None], ...] = (
    (re.compile(rf"^[{_CHINESE_NUMERAL}]+、\s*\S"), 1),
    (re.compile(rf"^[（(][{_CHINESE_NUMERAL}]+[)）]\s*\S"), 2),
    (re.compile(rf"^第[{_CHINESE_NUMERAL}\d]+章"), 1),
    (re.compile(rf"^第[{_CHINESE_NUMERAL}\d]+节"), 2),
    (re.compile(rf"^第[{_CHINESE_NUMERAL}\d]+条"), 3),
    # ``1.1`` / ``1.1.1``: level is the number of dotted parts. A lone ``1.``
    # is a hand-typed step, never a heading.
    # A number followed by a unit (``1.5 倍``) is a quantity, not a section.
    (re.compile(r"^\d{1,2}(?:\.\d{1,2}){1,3}\.?\s*(?![倍元%％个天日时分秒万千米])[^\d.\s]"), None),
)
_BULLET_FORMATS = {"bullet"}


def _heading_level(style_name: str) -> int | None:
    if not style_name:
        return None
    lower = style_name.lower()
    if "heading" in lower or "标题" in style_name:
        digits = "".join(character for character in style_name if character.isdigit())
        if digits:
            return int(digits)
    return None


def _chinese_number(value: int) -> str:
    digits = "零一二三四五六七八九"
    if value <= 0 or value >= 100:
        return str(value)
    if value < 10:
        return digits[value]
    tens, ones = divmod(value, 10)
    return ("" if tens == 1 else digits[tens]) + "十" + (digits[ones] if ones else "")


def _roman(value: int) -> str:
    if value <= 0 or value >= 4000:
        return str(value)
    pairs = (
        (1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
        (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i"),
    )
    result = ""
    for amount, symbol in pairs:
        while value >= amount:
            result += symbol
            value -= amount
    return result


def _letter(value: int) -> str:
    if value <= 0:
        return str(value)
    return chr(ord("a") + (value - 1) % 26) * ((value - 1) // 26 + 1)


def _format_number(value: int, number_format: str) -> tuple[str, bool]:
    """Render one counter; the flag is true when the format was not recognised."""

    if number_format in {"decimal", "decimalZero"}:
        return (f"{value:02d}" if number_format == "decimalZero" else str(value)), False
    if number_format in {"chineseCounting", "chineseCountingThousand", "chineseLegalSimplified"}:
        return _chinese_number(value), False
    if number_format == "ideographTraditional":
        stems = "甲乙丙丁戊己庚辛壬癸"
        return (stems[value - 1] if 1 <= value <= len(stems) else str(value)), False
    if number_format == "lowerLetter":
        return _letter(value), False
    if number_format == "upperLetter":
        return _letter(value).upper(), False
    if number_format == "lowerRoman":
        return _roman(value), False
    if number_format == "upperRoman":
        return _roman(value).upper(), False
    if number_format == "decimalEnclosedCircle":
        return (chr(0x2460 + value - 1) if 1 <= value <= 20 else str(value)), False
    if number_format == "none":
        return "", False
    return str(value), True


@dataclass(frozen=True)
class _Level:
    start: int
    number_format: str
    text: str


@dataclass
class _Numbering:
    """Word auto-numbering state: definitions plus running counters per list."""

    levels: dict[str, dict[int, _Level]] = field(default_factory=dict)
    counters: dict[str, dict[int, int]] = field(default_factory=dict)

    @classmethod
    def from_document(cls, document) -> _Numbering:
        from docx.oxml.ns import qn

        numbering = cls()
        try:
            root = document.part.numbering_part.element
        except Exception:  # noqa: BLE001 - documents without numbering definitions
            return numbering
        abstract: dict[str, dict[int, _Level]] = {}
        for node in root.findall(qn("w:abstractNum")):
            levels: dict[int, _Level] = {}
            for level in node.findall(qn("w:lvl")):
                levels[int(level.get(qn("w:ilvl"), "0"))] = _Level(
                    start=int(_child_val(level, "w:start") or 1),
                    number_format=_child_val(level, "w:numFmt") or "decimal",
                    text=_child_val(level, "w:lvlText") or "",
                )
            abstract[node.get(qn("w:abstractNumId"), "")] = levels
        for node in root.findall(qn("w:num")):
            levels = dict(abstract.get(_child_val(node, "w:abstractNumId") or "", {}))
            for override in node.findall(qn("w:lvlOverride")):
                ilvl = int(override.get(qn("w:ilvl"), "0"))
                start = _child_val(override, "w:startOverride")
                if start is not None and ilvl in levels:
                    base = levels[ilvl]
                    levels[ilvl] = _Level(int(start), base.number_format, base.text)
            numbering.levels[node.get(qn("w:numId"), "")] = levels
        return numbering

    def next_label(self, num_id: str, ilvl: int) -> tuple[str, str, bool] | None:
        """Advance the list counter and return ``(label, format, fallback)``."""

        levels = self.levels.get(num_id)
        if not levels or ilvl not in levels:
            return None
        counters = self.counters.setdefault(num_id, {})
        level = levels[ilvl]
        counters[ilvl] = counters[ilvl] + 1 if ilvl in counters else level.start
        for deeper in [key for key in counters if key > ilvl]:
            del counters[deeper]
        if level.number_format in _BULLET_FORMATS:
            return "-", level.number_format, False
        fallback = False

        def substitute(match: re.Match[str]) -> str:
            nonlocal fallback
            target = int(match.group(1)) - 1
            target_level = levels.get(target)
            if target_level is None:
                return ""
            value = counters.get(target, target_level.start)
            rendered, unknown = _format_number(value, target_level.number_format)
            fallback = fallback or unknown
            return rendered

        label = re.sub(r"%(\d)", substitute, level.text).strip()
        return label, level.number_format, fallback


def _child_val(node, tag: str) -> str | None:
    from docx.oxml.ns import qn

    child = node.find(qn(tag))
    return None if child is None else child.get(qn("w:val"))


def _style_chain(paragraph):
    style = getattr(paragraph, "style", None)
    seen: set[int] = set()
    while style is not None and id(style) not in seen:
        seen.add(id(style))
        yield style
        style = getattr(style, "base_style", None)


def _paragraph_numbering(paragraph) -> tuple[str, int, str] | None:
    """Return ``(numId, ilvl, source)`` from the paragraph or its style chain."""

    from docx.oxml.ns import qn

    def read(ppr) -> tuple[str | None, int | None]:
        if ppr is None:
            return None, None
        num_pr = ppr.find(qn("w:numPr"))
        if num_pr is None:
            return None, None
        num_id = _child_val(num_pr, "w:numId")
        ilvl = _child_val(num_pr, "w:ilvl")
        return num_id, int(ilvl) if ilvl is not None else None

    num_id, ilvl = read(paragraph._p.pPr)
    source = "paragraph"
    if num_id is None:
        for style in _style_chain(paragraph):
            style_num, style_ilvl = read(style.element.pPr)
            if style_num is not None:
                num_id, source = style_num, "style"
                ilvl = style_ilvl if ilvl is None else ilvl
                break
    if num_id is None or num_id == "0":
        return None
    return num_id, ilvl or 0, source


def _outline_level(paragraph) -> int | None:
    from docx.oxml.ns import qn

    candidates = [paragraph._p.pPr] + [style.element.pPr for style in _style_chain(paragraph)]
    for ppr in candidates:
        if ppr is None:
            continue
        node = ppr.find(qn("w:outlineLvl"))
        if node is not None:
            value = int(node.get(qn("w:val"), "9"))
            return value + 1 if 0 <= value <= 8 else None
    return None


def _is_bold(paragraph) -> bool:
    runs = [run for run in paragraph.runs if run.text.strip()]
    if not runs:
        return False
    style_bold = any(getattr(style.font, "bold", None) for style in _style_chain(paragraph))
    return all(run.bold is True or (run.bold is None and style_bold) for run in runs)


def _looks_like_heading_text(text: str) -> bool:
    return (
        len(text) <= _HEADING_MAX_CHARS
        and not (set(text) & _SENTENCE_END_CHARS)
        and not text.endswith(_LEAD_IN_END_CHARS)
    )


def _pattern_heading_level(text: str) -> int | None:
    for pattern, level in _HEADING_PATTERNS:
        match = pattern.match(text)
        if match is None:
            continue
        if level is not None:
            return level
        return match.group(0).split()[0].rstrip(".").count(".") + 1
    return None


def _paragraph_images(paragraph, document, *, position: int) -> list[Block]:
    from docx.oxml.ns import qn

    blocks: list[Block] = []
    seen: set[str] = set()
    for element in paragraph._p.iter():
        if not element.tag.endswith("}blip"):
            continue
        relationship_id = element.get(qn("r:embed"))
        if not relationship_id or relationship_id in seen:
            continue
        seen.add(relationship_id)
        part = document.part.related_parts.get(relationship_id)
        blob = bytes(getattr(part, "blob", b"") or b"")
        digest = hashlib.sha256(blob).hexdigest() if blob else ""
        blocks.append(
            Block(
                text=IMAGE_PLACEHOLDER_TEXT,
                block_type="image",
                parser_name="native_docx",
                source_ref=f"docx:image:{position}:{relationship_id}",
                metadata={
                    "relationship_id": relationship_id,
                    "content_type": str(getattr(part, "content_type", "") or ""),
                    "content_hash": digest,
                    "source_position": position,
                    "image_redaction_required": True,
                    # Not yet described by vision/OCR: the chunker folds it into
                    # the neighbouring text instead of indexing the placeholder.
                    "placeholder": True,
                },
            )
        )
    return blocks


def _table_rows(table) -> tuple[list[str], list[dict], int]:
    rows: list[str] = []
    cells: list[dict] = []
    max_columns = 0
    for row_index, row in enumerate(table.rows):
        values: list[str] = []
        column = 0
        seen_cells: set[int] = set()
        for cell in row.cells:
            cell_identity = id(cell._tc)
            if cell_identity in seen_cells:
                continue
            seen_cells.add(cell_identity)
            text = " ".join(part.strip() for part in cell.text.splitlines() if part.strip())
            properties = cell._tc.tcPr
            grid_span = int(properties.gridSpan.val) if properties is not None and properties.gridSpan is not None else 1
            vertical_merge = None
            if properties is not None and properties.vMerge is not None:
                vertical_merge = str(properties.vMerge.val or "continue")
            values.append(text)
            cells.append(
                {
                    "row": row_index,
                    "column": column,
                    "text": text,
                    "column_span": grid_span,
                    "vertical_merge": vertical_merge,
                }
            )
            column += grid_span
        max_columns = max(max_columns, column)
        rows.append("| " + " | ".join(values) + " |")
    return rows, cells, max_columns


def _table_blocks(table, heading_path: list[str], *, table_index: int, position: int) -> list[Block]:
    rows, cells, column_count = _table_rows(table)
    if not rows:
        return []
    header = rows[0]
    data_rows = rows[1:] or [rows[0]]
    segments: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    current_chars = len(header)
    first_data_index = 1 if len(rows) > 1 else 0
    for row_index, row_text in enumerate(data_rows, start=first_data_index):
        if current and current_chars + len(row_text) > _TABLE_SEGMENT_CHARS:
            segments.append(current)
            current = []
            current_chars = len(header)
        current.append((row_index, row_text))
        current_chars += len(row_text)
    if current:
        segments.append(current)

    blocks: list[Block] = []
    for segment_index, segment in enumerate(segments):
        row_indexes = {row_index for row_index, _ in segment}
        text_rows = [row_text for _, row_text in segment]
        if len(rows) > 1:
            text_rows.insert(0, header)
            row_indexes.add(0)
        blocks.append(
            Block(
                text="\n".join(text_rows),
                heading_path=list(heading_path),
                block_type="table",
                parser_name="native_docx",
                source_ref=f"docx:table:{table_index}:segment:{segment_index}",
                metadata={
                    "table_id": table_index,
                    "table_segment": segment_index,
                    "source_position": position,
                    "row_count": len(rows),
                    "column_count": column_count,
                    "header": header,
                    "cells": [cell for cell in cells if cell["row"] in row_indexes],
                },
            )
        )
    return blocks


def parse_docx(data: bytes) -> ParsedDocument:
    try:
        from docx import Document as DocxDocument
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("解析 DOCX 需要 python-docx,请安装:pip install python-docx") from exc

    document = DocxDocument(io.BytesIO(data))
    numbering = _Numbering.from_document(document)
    blocks: list[Block] = []
    heading_stack: list[tuple[int, str, bool]] = []
    heading_blocks: list[Block] = []
    table_index = 0

    def current_path() -> list[str]:
        return [title for _, title, _ in heading_stack]

    def push_heading(level: int, title: str, *, weak: bool) -> None:
        while heading_stack and heading_stack[-1][0] >= level:
            heading_stack.pop()
        heading_stack.append((level, title, weak))

    for position, element in enumerate(document.element.body.iterchildren()):
        if element.tag.endswith("}p"):
            paragraph = Paragraph(element, document)
            text = (paragraph.text or "").strip()
            style_name = getattr(getattr(paragraph, "style", None), "name", "") or ""
            list_metadata: dict = {}
            numbering_ref = _paragraph_numbering(paragraph) if text else None
            if numbering_ref is not None:
                num_id, ilvl, source = numbering_ref
                rendered = numbering.next_label(num_id, ilvl)
                if rendered is not None and rendered[0]:
                    label, number_format, fallback = rendered
                    separator = "" if label[-1] in "、）" and number_format not in _BULLET_FORMATS else " "
                    text = f"{label}{separator}{text}"
                    list_metadata = {
                        "list_number": label,
                        "list_level": ilvl,
                        "numbering_source": source,
                    }
                    if fallback:
                        list_metadata["numbering_fallback"] = True
            level = (_outline_level(paragraph) or _heading_level(style_name)) if text else None
            weak = False
            if text and level is None and numbering_ref is None and _looks_like_heading_text(text):
                level = _pattern_heading_level(text)
                if level is None and len(text) <= _WEAK_HEADING_MAX_CHARS and _is_bold(paragraph):
                    level = max((lvl for lvl, _, is_weak in heading_stack if not is_weak), default=0) + 1
                    weak = True
            if text and level is not None:
                push_heading(level, text, weak=weak)
                heading_blocks.append(
                    Block(
                        text=text,
                        heading_path=current_path()[:-1],
                        parser_name="native_docx",
                        source_ref=f"docx:paragraph:{position}",
                        metadata={"source_position": position, **list_metadata},
                    )
                )
            elif text:
                blocks.append(
                    Block(
                        text=text,
                        heading_path=current_path(),
                        parser_name="native_docx",
                        source_ref=f"docx:paragraph:{position}",
                        metadata={"source_position": position, **list_metadata},
                    )
                )
            images = _paragraph_images(paragraph, document, position=position)
            for image in images:
                image.heading_path = current_path()
            blocks.extend(images)
        elif element.tag.endswith("}tbl"):
            table = Table(element, document)
            blocks.extend(
                _table_blocks(
                    table,
                    current_path(),
                    table_index=table_index,
                    position=position,
                )
            )
            table_index += 1

    if heading_blocks and not any(block.block_type != "image" for block in blocks):
        # A document made only of heading-like lines keeps them as body text
        # rather than producing no chunks at all.
        blocks = sorted(
            heading_blocks + blocks, key=lambda block: block.metadata.get("source_position", 0)
        )
    warnings = _image_warnings(blocks)
    return ParsedDocument(
        blocks=blocks,
        page_count=0,
        parser_name="native_docx",
        warnings=warnings,
        metadata={"table_count": table_index},
    )


def _image_warnings(blocks: list[Block]) -> list[str]:
    from app.ingestion.chunker import placeholder_fold_targets

    placeholders = sum(
        1 for block in blocks if block.block_type == "image" and block.metadata.get("placeholder")
    )
    if not placeholders:
        return []
    text_blocks = sum(1 for block in blocks if block.block_type == "text")
    warnings: list[str] = []
    if (
        placeholders >= _VISION_RECOMMENDED_MIN_IMAGES
        or placeholders / max(text_blocks, 1) >= _VISION_RECOMMENDED_RATIO
    ):
        warnings.append(f"vision_recommended:{placeholders}")
    dropped = sum(1 for target in placeholder_fold_targets(blocks).values() if target is None)
    if dropped:
        warnings.append(f"image_placeholders_without_text:{dropped}")
    return warnings
