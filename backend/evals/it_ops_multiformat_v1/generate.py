"""Build the it_ops_multiformat_v1 evaluation suite from its source spec.

The corpus is fully synthetic (a fictional group, "澄湾示例集团"). The spec in
``corpus_dev.py`` and ``corpus_holdout.py`` holds every document's content and
every question; this script renders the documents into their formats and
writes the manifest, the case files and one canonical text per document.

    uv run --locked python evals/it_ops_multiformat_v1/generate.py   # from backend/

Output is deterministic: PDFs are saved without a new file id and with fixed
metadata; DOCX/XLSX packages are rewritten with fixed timestamps. Running it
again on an unchanged spec reproduces the committed hashes; a changed spec
changes them, and the suite version must then be raised.

Rendering choices mirror what the review (Q-11) says the Markdown-only corpus
never exercised:

- PDF: single-column text, two-column pages, ruled tables, a scanned page
  (text rasterised to an image, no text layer);
- DOCX: Heading styles, manual headings ("一、…" in bold), auto-numbered
  steps (restarted per list) and inline screenshots between steps;
- XLSX: several sheets, merged cells, a hidden sheet;
- CSV: UTF-8 with commas and GB18030 with semicolons.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import sys
import zipfile
from datetime import datetime
from pathlib import Path

import docx
import fitz  # PyMuPDF
from docx.enum.text import WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches
from openpyxl import Workbook

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from corpus_dev import TOPICS as DEV_TOPICS  # noqa: E402
from corpus_holdout import TOPICS as HOLDOUT_TOPICS  # noqa: E402
from suite_meta import AGENT_CASES, META  # noqa: E402

FIXED_TIME = datetime(2026, 9, 1, 0, 0, 0)
FONT = "china-s"
PAGE_W, PAGE_H = 595, 842
MARGIN_X, MARGIN_TOP, MARGIN_BOTTOM = 60, 64, 70
IMAGE_PREFIX = "[图片] "
EXTENSIONS = {"md": ".md", "pdf": ".pdf", "docx": ".docx", "xlsx": ".xlsx", "csv": ".csv"}


# ---------------------------------------------------------------- helpers

def _units(text: str) -> float:
    return sum(1.0 if ord(char) > 127 else 0.56 for char in text)


def _lines(text: str, width: float, size: float) -> int:
    per_line = max(1.0, width / size)
    return sum(max(1, math.ceil(_units(part) / per_line)) for part in text.split("\n"))


def _image_png(lines: list[str], *, width: int = 380) -> bytes:
    """A small screenshot-like image: the text only exists as pixels."""

    height = 36 + 26 * len(lines)
    doc = fitz.open()
    page = doc.new_page(width=width, height=height)
    page.draw_rect(fitz.Rect(4, 4, width - 4, height - 4), color=(0.45, 0.45, 0.5), width=1.2)
    page.draw_rect(fitz.Rect(4, 4, width - 4, 22), color=None, fill=(0.85, 0.88, 0.93))
    for index, line in enumerate(lines):
        page.insert_text((16, 44 + 26 * index), line, fontsize=12, fontname=FONT)
    png = page.get_pixmap(dpi=144).tobytes("png")
    doc.close()
    return png


def _numbered(items: list[str]) -> list[str]:
    return [f"{index}. {item}" for index, item in enumerate(items, start=1)]


def _table_lines(rows: list[list[str]]) -> list[str]:
    return ["| " + " | ".join(row) + " |" for row in rows]


# ---------------------------------------------------------------- canonical text

def canonical_text(document: dict) -> str:
    """What a correct parser should extract; image-only text is marked."""

    out: list[str] = []
    fmt = document["format"]
    if fmt in {"xlsx", "csv"}:
        for sheet in document.get("sheets") or [{"name": "", "rows": document["rows"]}]:
            if sheet.get("hidden"):
                out.extend(IMAGE_PREFIX.replace("图片", "隐藏表") + line for line in _table_lines(sheet["rows"]))
                continue
            rows = [list(row) for row in sheet["rows"]]
            for merge in sheet.get("fill", []):
                column, first, last = merge
                for index in range(first, last + 1):
                    rows[index][column] = rows[first][column]
            out.extend(_table_lines(rows))
        return "\n".join(out) + "\n"
    for block in document["blocks"]:
        kind = block[0]
        if kind in {"h", "manual"}:
            out.append(block[-1])
        elif kind == "p":
            out.append(block[1])
        elif kind == "ol":
            for item in _numbered(block[1]):
                if isinstance(item, str):
                    out.append(item)
        elif kind == "steps":
            number = 0
            for item in block[1]:
                if isinstance(item, dict):
                    out.extend(IMAGE_PREFIX + line for line in item["shot"])
                else:
                    number += 1
                    out.append(f"{number}. {item}")
        elif kind == "ul":
            out.extend(block[1])
        elif kind == "table":
            out.extend(_table_lines(block[1]))
        elif kind == "cols":
            out.extend(block[1])
            out.extend(block[2])
        elif kind == "scan":
            out.extend(IMAGE_PREFIX + line for line in block[1])
        elif kind == "page":
            continue
        else:
            raise ValueError(f"unknown block {kind}")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- Markdown

def render_md(document: dict) -> bytes:
    out: list[str] = []
    for block in document["blocks"]:
        kind = block[0]
        if kind == "h":
            out.extend(["#" * block[1] + " " + block[2], ""])
        elif kind == "p":
            out.extend([block[1], ""])
        elif kind == "ol":
            out.extend([*_numbered(block[1]), ""])
        elif kind == "ul":
            out.extend([*("- " + item for item in block[1]), ""])
        elif kind == "table":
            rows = block[1]
            out.extend([_table_lines(rows)[0], "| " + " | ".join("---" for _ in rows[0]) + " |",
                        *_table_lines(rows[1:]), ""])
        elif kind == "page":
            continue
        else:
            raise ValueError(f"block {kind} not supported in Markdown")
    return ("\n".join(out).rstrip() + "\n").encode("utf-8")


# ---------------------------------------------------------------- PDF

class _PdfWriter:
    def __init__(self, title: str) -> None:
        self.doc = fitz.open()
        self.title = title
        self.page = None
        self.y = 0.0
        self.new_page()

    def new_page(self) -> None:
        self.page = self.doc.new_page(width=PAGE_W, height=PAGE_H)
        self.y = MARGIN_TOP

    def _ensure(self, height: float) -> None:
        if self.y + height > PAGE_H - MARGIN_BOTTOM:
            self.new_page()

    def text(self, text: str, *, size: float = 11, gap: float = 8, x0: float = MARGIN_X,
             x1: float = PAGE_W - MARGIN_X) -> None:
        width = x1 - x0
        height = _lines(text, width - 4, size) * size * 1.5 + 4
        self._ensure(height)
        rect = fitz.Rect(x0, self.y, x1, self.y + height)
        # insert_textbox draws nothing when the text overflows; grow, then fail loudly.
        for _ in range(40):
            if self.page.insert_textbox(rect, text, fontsize=size, fontname=FONT) >= 0:
                break
            rect.y1 += size * 1.5
        else:
            raise ValueError(f"PDF text does not fit: {text[:40]}")
        self.y = rect.y1 + gap

    def table(self, rows: list[list[str]]) -> None:
        width = PAGE_W - 2 * MARGIN_X
        # An ASCII token (an IP, a time range) cannot wrap: its column must hold it whole.
        weights = [
            max(2.0, max(_units(row[index]) for row in rows) * 0.8,
                max(_units(token) for row in rows for token in row[index].split() or [""]) + 1.5)
            for index in range(len(rows[0]))
        ]
        total = sum(weights)
        widths = [width * weight / total for weight in weights]
        size = 10
        for row_index, row in enumerate(rows):
            # One spare line: token wrapping needs more lines than the unit estimate.
            height = (max(_lines(cell, w - 8, size) for cell, w in zip(row, widths)) + 1) * size * 1.5 + 6
            if self.y + height > PAGE_H - MARGIN_BOTTOM:
                self.new_page()
            x = MARGIN_X
            for cell, w in zip(row, widths):
                rect = fitz.Rect(x, self.y, x + w, self.y + height)
                self.page.draw_rect(rect, color=(0, 0, 0), width=0.8,
                                    fill=(0.9, 0.92, 0.95) if row_index == 0 else None)
                inner = fitz.Rect(x + 4, self.y + 4, x + w - 4, self.y + height)
                for cell_size in (size, 9, 8, 7):
                    if self.page.insert_textbox(inner, cell, fontsize=cell_size, fontname=FONT) >= 0:
                        break
                else:
                    raise ValueError(f"PDF table cell does not fit: {cell}")
                x += w
            self.y += height
        self.y += 12

    def columns(self, left: list[str], right: list[str]) -> None:
        gutter = 24
        column = (PAGE_W - 2 * MARGIN_X - gutter) / 2
        needed = max(
            sum(_lines(p, column - 4, 10.5) * 10.5 * 1.5 + 14 for p in side) for side in (left, right)
        )
        self._ensure(needed)
        top = self.y
        bottoms = []
        for side, x0 in ((left, MARGIN_X), (right, MARGIN_X + column + gutter)):
            self.y = top
            for paragraph in side:
                self.text(paragraph, size=10.5, gap=10, x0=x0, x1=x0 + column)
            bottoms.append(self.y)
        self.y = max(bottoms) + 6

    def scan(self, lines: list[str]) -> None:
        """A scanned page: the text is rasterised, the page has no text layer."""

        source = fitz.open()
        page = source.new_page(width=PAGE_W, height=PAGE_H)
        for index, line in enumerate(lines):
            page.insert_text((70, 110 + index * 30), line, fontsize=13, fontname=FONT)
        pixmap = page.get_pixmap(dpi=110, colorspace=fitz.csGRAY)
        source.close()
        self.new_page()
        self.page.insert_image(self.page.rect, stream=pixmap.tobytes("png"))
        self.new_page()

    def finish(self) -> bytes:
        # Drop a trailing empty page left by a page break or a scan.
        last = self.doc[-1]
        if not last.get_text().strip() and not last.get_images() and len(self.doc) > 1:
            self.doc.delete_page(-1)
        stamp = "D:20260901000000+08'00'"
        self.doc.set_metadata({"title": self.title, "author": "澄湾示例集团（虚构）",
                               "producer": "it_ops_multiformat_v1/generate.py",
                               "creator": "it_ops_multiformat_v1/generate.py",
                               "creationDate": stamp, "modDate": stamp})
        return self.doc.tobytes(garbage=4, deflate=True, no_new_id=True)


def render_pdf(document: dict) -> bytes:
    writer = _PdfWriter(document["title"])
    for block in document["blocks"]:
        kind = block[0]
        if kind == "h":
            writer.text(block[2], size=18 if block[1] == 1 else 14, gap=10)
        elif kind == "p":
            writer.text(block[1])
        elif kind in {"ol", "ul"}:
            items = _numbered(block[1]) if kind == "ol" else ["• " + item for item in block[1]]
            for item in items:
                writer.text(item, gap=5)
            writer.y += 4
        elif kind == "table":
            writer.table(block[1])
        elif kind == "cols":
            writer.columns(block[1], block[2])
        elif kind == "scan":
            writer.scan(block[1])
        elif kind == "page":
            writer.new_page()
        else:
            raise ValueError(f"block {kind} not supported in PDF")
    return writer.finish()


# ---------------------------------------------------------------- DOCX

def _restart_numbering(document: docx.document.Document) -> int:
    """A new w:num over the 'List Number' abstract list, restarting at 1."""

    numbering = document.part.numbering_part.element
    style_num_id = document.styles["List Number"].element.pPr.numPr.numId.val
    abstract = None
    for num in numbering.findall(qn("w:num")):
        if num.get(qn("w:numId")) == str(style_num_id):
            abstract = num.find(qn("w:abstractNumId")).get(qn("w:val"))
    existing = [int(num.get(qn("w:numId"))) for num in numbering.findall(qn("w:num"))]
    num_id = max(existing) + 1
    num = OxmlElement("w:num")
    num.set(qn("w:numId"), str(num_id))
    abstract_ref = OxmlElement("w:abstractNumId")
    abstract_ref.set(qn("w:val"), abstract)
    num.append(abstract_ref)
    override = OxmlElement("w:lvlOverride")
    override.set(qn("w:ilvl"), "0")
    start = OxmlElement("w:startOverride")
    start.set(qn("w:val"), "1")
    override.append(start)
    num.append(override)
    numbering.append(num)
    return num_id


def _numbered_paragraph(document, text: str, num_id: int) -> None:
    paragraph = document.add_paragraph(text, style="List Number")
    p_pr = paragraph._p.get_or_add_pPr()
    num_pr = OxmlElement("w:numPr")
    ilvl = OxmlElement("w:ilvl")
    ilvl.set(qn("w:val"), "0")
    num = OxmlElement("w:numId")
    num.set(qn("w:val"), str(num_id))
    num_pr.append(ilvl)
    num_pr.append(num)
    p_pr.insert(0, num_pr)


def render_docx(document: dict) -> bytes:
    out = docx.Document()
    out.core_properties.author = "澄湾示例集团（虚构）"
    out.core_properties.title = document["title"]
    out.core_properties.created = FIXED_TIME
    out.core_properties.modified = FIXED_TIME
    out.core_properties.last_modified_by = "generate.py"
    out.core_properties.revision = 1
    for block in document["blocks"]:
        kind = block[0]
        if kind == "h":
            out.add_heading(block[2], level=block[1])
        elif kind == "manual":
            paragraph = out.add_paragraph()
            paragraph.add_run(block[1]).bold = True
        elif kind == "p":
            out.add_paragraph(block[1])
        elif kind in {"ol", "steps"}:
            num_id = _restart_numbering(out)
            for item in block[1]:
                if isinstance(item, dict):
                    out.add_picture(io.BytesIO(_image_png(item["shot"])), width=Inches(3.6))
                else:
                    _numbered_paragraph(out, item, num_id)
        elif kind == "ul":
            for item in block[1]:
                out.add_paragraph(item, style="List Bullet")
        elif kind == "table":
            rows = block[1]
            table = out.add_table(rows=len(rows), cols=len(rows[0]))
            table.style = "Table Grid"
            for r, row in enumerate(rows):
                for c, cell in enumerate(row):
                    table.cell(r, c).text = cell
        elif kind == "page":
            out.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
        else:
            raise ValueError(f"block {kind} not supported in DOCX")
    buffer = io.BytesIO()
    out.save(buffer)
    return _normalise_zip(buffer.getvalue())


# ---------------------------------------------------------------- XLSX / CSV

def render_xlsx(document: dict) -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)
    for sheet_spec in document["sheets"]:
        sheet = workbook.create_sheet(sheet_spec["name"])
        for row in sheet_spec["rows"]:
            sheet.append(list(row))
        for column, first, last in sheet_spec.get("fill", []):
            # Merged range: the value lives in the first cell only.
            letter = chr(ord("A") + column)
            for index in range(first + 1, last + 1):
                sheet.cell(row=index + 1, column=column + 1).value = None
            sheet.merge_cells(f"{letter}{first + 1}:{letter}{last + 1}")
        if sheet_spec.get("hidden"):
            sheet.sheet_state = "hidden"
    workbook.properties.creator = "澄湾示例集团（虚构）"
    workbook.properties.created = FIXED_TIME
    workbook.properties.modified = FIXED_TIME
    buffer = io.BytesIO()
    workbook.save(buffer)
    return _normalise_zip(buffer.getvalue())


def render_csv(document: dict) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=document.get("delimiter", ","), lineterminator="\n")
    writer.writerows(document["rows"])
    return buffer.getvalue().encode(document.get("encoding", "utf-8"))


_CORE_TIMES = re.compile(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(<)")


def _normalise_zip(data: bytes) -> bytes:
    """Fixed entry timestamps and core-property times: same spec, same bytes."""

    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            content = source.read(info.filename)
            if info.filename == "docProps/core.xml":
                content = _CORE_TIMES.sub(rb"\g<1>2026-09-01T00:00:00Z\g<2>", content)
            entry = zipfile.ZipInfo(info.filename, date_time=FIXED_TIME.timetuple()[:6])
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            target.writestr(entry, content)
    return out.getvalue()


RENDERERS = {"md": render_md, "pdf": render_pdf, "docx": render_docx, "xlsx": render_xlsx, "csv": render_csv}


# ---------------------------------------------------------------- suite

def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def build() -> dict:
    documents_dir = ROOT / "documents"
    text_dir = ROOT / "source_text"
    documents_dir.mkdir(exist_ok=True)
    text_dir.mkdir(exist_ok=True)
    manifest_documents: list[dict] = []
    rag_cases: list[dict] = []
    for split, topics in (("dev", DEV_TOPICS), ("holdout", HOLDOUT_TOPICS)):
        for topic in topics:
            for document in topic["documents"]:
                name = f"{document['id']}{EXTENSIONS[document['format']]}"
                data = RENDERERS[document["format"]](document)
                (documents_dir / name).write_bytes(data)
                text = canonical_text(document)
                (text_dir / f"{document['id']}.txt").write_text(text, encoding="utf-8")
                entry = {
                    "document_id": document["id"],
                    "path": f"documents/{name}",
                    "split": split,
                    "topic": topic["topic"],
                    "format": document["format"],
                    "features": document.get("features", []),
                    "title": document["title"],
                    "sha256": _sha(data),
                    "source_text_path": f"source_text/{document['id']}.txt",
                    "source_text_sha256": _sha(text.encode("utf-8")),
                }
                if document.get("applicability"):
                    entry["applicability"] = document["applicability"]
                if document.get("requires"):
                    entry["requires"] = document["requires"]
                manifest_documents.append(entry)
            for case in topic["cases"]:
                rag_cases.append({"split": split, **case})
    rag_bytes = _canonical_json(rag_cases)
    agent_bytes = _canonical_json(AGENT_CASES)
    (ROOT / "rag_cases.json").write_bytes(rag_bytes)
    (ROOT / "agent_cases.json").write_bytes(agent_bytes)
    manifest = {
        **META,
        "documents": manifest_documents,
        "rag_cases_path": "rag_cases.json",
        "rag_cases_sha256": _sha(rag_bytes),
        "agent_cases_path": "agent_cases.json",
        "agent_cases_sha256": _sha(agent_bytes),
    }
    (ROOT / "manifest.json").write_bytes(_canonical_json(manifest))
    return manifest


if __name__ == "__main__":
    result = build()
    print(json.dumps({"documents": len(result["documents"]),
                      "rag_cases_sha256": result["rag_cases_sha256"]}, ensure_ascii=False))
