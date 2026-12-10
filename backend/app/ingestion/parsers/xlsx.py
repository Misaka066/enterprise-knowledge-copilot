"""XLSX parser: one table per visible sheet, split into header-repeating segments (G-05).

Merged cells are expanded to every covered cell, formulas contribute the
value Excel cached when it last saved the file, and hidden sheets are
skipped. Rows and columns beyond the limits are cut off with a warning, as
are sheets beyond ``MAX_SHEETS``. Warnings carry counts, never sheet names or
cell text.
"""

from __future__ import annotations

import datetime as dt
import io

from app.ingestion.base import ParsedDocument
from app.ingestion.parsers.tabular import (
    MAX_COLUMNS,
    MAX_ROWS,
    cell_text,
    table_blocks,
    trim_rows,
)

MAX_SHEETS = 20


def _format(value, number_format: str) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, dt.datetime):
        if value.time() == dt.time(0, 0):
            return value.date().isoformat()
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, (dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, (int, float)):
        if "%" in (number_format or ""):
            return f"{value * 100:.10g}%"
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return f"{value:.10g}" if isinstance(value, float) else str(value)
    return cell_text(str(value))


def _formulas_without_value(data: bytes, grids: dict[str, list[list[str]]]) -> int:
    """Formula cells Excel never calculated (files written by scripts): the
    cached value is missing, so the parse shows them empty."""

    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    missing = 0
    try:
        for title, grid in grids.items():
            sheet = workbook[title]
            for row_index, row in enumerate(sheet.iter_rows(max_row=len(grid), values_only=True)):
                cells = grid[row_index]
                for column_index, value in enumerate(row[: len(cells)]):
                    if isinstance(value, str) and value.startswith("=") and not cells[column_index]:
                        missing += 1
    finally:
        workbook.close()
    return missing


def parse_xlsx(data: bytes) -> ParsedDocument:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("解析 XLSX 需要 openpyxl") from exc

    # Full mode, not read_only: merged ranges are only available there. The
    # upload check has already bounded the archive's uncompressed size.
    workbook = load_workbook(io.BytesIO(data), read_only=False, data_only=True)
    blocks = []
    warnings: list[str] = []
    rows_cut = columns_cut = 0
    grids: dict[str, list[list[str]]] = {}
    visible = [sheet for sheet in workbook.worksheets if sheet.sheet_state == "visible"]
    hidden = len(workbook.worksheets) - len(visible)
    for sheet_index, sheet in enumerate(visible[:MAX_SHEETS]):
        max_row = sheet.max_row or 0
        max_column = sheet.max_column or 0
        if max_row > MAX_ROWS + 1:
            rows_cut += 1
        if max_column > MAX_COLUMNS:
            columns_cut += 1
        row_limit = min(max_row, MAX_ROWS + 1)
        column_limit = min(max_column, MAX_COLUMNS)
        merged: dict[tuple[int, int], tuple[int, int]] = {}
        for cell_range in sheet.merged_cells.ranges:
            for row in range(cell_range.min_row, min(cell_range.max_row, row_limit) + 1):
                for column in range(cell_range.min_col, min(cell_range.max_col, column_limit) + 1):
                    merged[(row, column)] = (cell_range.min_row, cell_range.min_col)
        grid: list[list[str]] = []
        for row in sheet.iter_rows(min_row=1, max_row=row_limit, max_col=column_limit):
            grid.append([_format(cell.value, cell.number_format) for cell in row])
        grids[sheet.title] = [list(row) for row in grid]
        for (row, column), (origin_row, origin_column) in merged.items():
            if (row, column) != (origin_row, origin_column) and row <= len(grid):
                grid[row - 1][column - 1] = grid[origin_row - 1][origin_column - 1]
        blocks.extend(
            table_blocks(
                trim_rows(grid),
                heading_path=[cell_text(sheet.title)],
                parser_name="native_xlsx",
                source_prefix=f"xlsx:sheet:{sheet_index}",
                table_id=sheet_index,
                metadata={"sheet_index": sheet_index},
            )
        )
    workbook.close()
    if hidden:
        warnings.append(f"xlsx_hidden_sheets_skipped:{hidden}")
    if len(visible) > MAX_SHEETS:
        warnings.append(f"xlsx_sheets_truncated:{len(visible) - MAX_SHEETS}")
    if rows_cut:
        warnings.append(f"xlsx_rows_truncated:{rows_cut}")
    if columns_cut:
        warnings.append(f"xlsx_columns_truncated:{columns_cut}")
    uncalculated = _formulas_without_value(data, grids)
    if uncalculated:
        warnings.append(f"xlsx_formulas_without_cached_value:{uncalculated}")
    return ParsedDocument(blocks=blocks, page_count=0, warnings=warnings)
