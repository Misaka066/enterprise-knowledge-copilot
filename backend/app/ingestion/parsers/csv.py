"""CSV parser: one table, split into header-repeating segments (G-05).

UTF-8 (with or without BOM) is tried first, then GB18030, which is what
Excel on Chinese Windows writes. The delimiter is sniffed among comma, tab,
semicolon and pipe.
"""

from __future__ import annotations

import csv
import io

from app.ingestion.base import ParsedDocument
from app.ingestion.parsers.tabular import (
    MAX_COLUMNS,
    MAX_ROWS,
    cell_text,
    table_blocks,
    trim_rows,
)


def decode_csv(data: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("unsupported CSV encoding")


def parse_csv(data: bytes) -> ParsedDocument:
    text = decode_csv(data)
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;|")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    grid: list[list[str]] = []
    rows_cut = columns_cut = False
    for row in reader:
        if len(grid) > MAX_ROWS:
            rows_cut = True
            break
        if len(row) > MAX_COLUMNS:
            columns_cut = True
        grid.append([cell_text(value) for value in row[:MAX_COLUMNS]])
    warnings: list[str] = []
    if rows_cut:
        warnings.append("csv_rows_truncated")
    if columns_cut:
        warnings.append("csv_columns_truncated")
    blocks = table_blocks(
        trim_rows(grid),
        heading_path=[],
        parser_name="native_csv",
        source_prefix="csv:table:0",
        table_id=0,
    )
    return ParsedDocument(blocks=blocks, page_count=0, warnings=warnings)
