"""Shared table → block segmentation for spreadsheets and CSV (G-05).

Rows are rendered like DOCX tables (``| a | b |``) and grouped into segments
of roughly ``SEGMENT_CHARS``; every segment repeats the header row, so a
chunk holding row 812 still says which column is which. Each segment is its
own ``table`` block with a distinct ``table_segment``, which the chunker
treats as a chunk boundary.
"""

from __future__ import annotations

import re

from app.ingestion.base import Block

SEGMENT_CHARS = 420
MAX_ROWS = 5000
MAX_COLUMNS = 50
MAX_CELL_CHARS = 500
_WHITESPACE = re.compile(r"\s+")


def cell_text(value: str) -> str:
    text = _WHITESPACE.sub(" ", value).strip().replace("|", "\\|")
    if len(text) > MAX_CELL_CHARS:
        text = text[: MAX_CELL_CHARS - 1] + "…"
    return text


def trim_rows(rows: list[list[str]]) -> list[tuple[int, list[str]]]:
    """Drop empty rows and trailing empty columns; keep 1-based source row numbers."""

    kept = [(number, row) for number, row in enumerate(rows, start=1) if any(cell for cell in row)]
    width = 0
    for _, row in kept:
        for index in range(len(row) - 1, -1, -1):
            if row[index]:
                width = max(width, index + 1)
                break
    return [(number, (row + [""] * width)[:width]) for number, row in kept]


def _render(row: list[str]) -> str:
    return "| " + " | ".join(row) + " |"


def table_blocks(
    rows: list[tuple[int, list[str]]],
    *,
    heading_path: list[str],
    parser_name: str,
    source_prefix: str,
    table_id: int,
    metadata: dict | None = None,
) -> list[Block]:
    """One ``table`` block per segment; the first row is the header."""

    if not rows:
        return []
    header_number, header_cells = rows[0]
    header = _render(header_cells)
    data = rows[1:] or rows[:1]
    segments: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    current_chars = len(header)
    for number, cells in data:
        text = _render(cells)
        if current and current_chars + len(text) > SEGMENT_CHARS:
            segments.append(current)
            current, current_chars = [], len(header)
        current.append((number, text))
        current_chars += len(text) + 1
    if current:
        segments.append(current)

    blocks: list[Block] = []
    for segment_index, segment in enumerate(segments):
        lines = [text for _, text in segment]
        if len(rows) > 1:
            lines.insert(0, header)
        blocks.append(
            Block(
                text="\n".join(lines),
                heading_path=list(heading_path),
                block_type="table",
                parser_name=parser_name,
                source_ref=f"{source_prefix}:segment:{segment_index}",
                metadata={
                    **(metadata or {}),
                    "table_id": table_id,
                    "table_segment": segment_index,
                    "header": header,
                    "header_row": header_number,
                    "row_start": segment[0][0],
                    "row_end": segment[-1][0],
                    "row_count": len(rows),
                    "column_count": len(header_cells),
                },
            )
        )
    return blocks
