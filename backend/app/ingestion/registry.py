import os
from collections.abc import Callable
from dataclasses import dataclass

from app.ingestion.base import ParsedDocument
from app.ingestion.parsers.csv import parse_csv
from app.ingestion.parsers.docx import parse_docx
from app.ingestion.parsers.image import parse_image
from app.ingestion.parsers.markdown import parse_markdown
from app.ingestion.parsers.pdf import parse_pdf
from app.ingestion.parsers.text import parse_text
from app.ingestion.parsers.xlsx import parse_xlsx

ParserFn = Callable[[bytes, str], ParsedDocument]


@dataclass(frozen=True)
class ParserAdapter:
    name: str
    parse: ParserFn


def _ext(filename: str) -> str:
    return os.path.splitext(filename)[1].lower().lstrip(".")


def _finalize(name: str, parsed: ParsedDocument) -> ParsedDocument:
    parsed.parser_name = name
    for block in parsed.blocks:
        if block.parser_name == "native":
            block.parser_name = name
    return parsed


def _wrap(name: str, parser: Callable[[bytes], ParsedDocument]) -> ParserAdapter:
    def parse(data: bytes, filename: str) -> ParsedDocument:
        return _finalize(name, parser(data))

    return ParserAdapter(name=name, parse=parse)


def _image(data: bytes, filename: str) -> ParsedDocument:
    return parse_image(data, filename=filename)


def _pdf_adapter(profile: str) -> ParserAdapter:
    """PDF adapter 把显式 profile 透传给 PyMuPDF；auto 由 pipeline 预扫描处理。"""

    def parse(data: bytes, filename: str) -> ParsedDocument:
        return _finalize("native_pdf", parse_pdf(data, profile=profile))

    return ParserAdapter(name="native_pdf", parse=parse)


def select_parser(filename: str, mime_type: str, *, profile: str = "fast") -> ParserAdapter:
    ext = _ext(filename)
    mime = mime_type or ""
    if ext == "pdf" or mime == "application/pdf":
        return _pdf_adapter(profile)
    if ext == "docx" or "wordprocessingml" in mime:
        return _wrap("native_docx", parse_docx)
    if ext == "xlsx" or "spreadsheetml" in mime:
        return _wrap("native_xlsx", parse_xlsx)
    if ext == "csv" or mime == "text/csv":
        return _wrap("native_csv", parse_csv)
    if ext in ("md", "markdown") or mime == "text/markdown":
        return _wrap("native_markdown", parse_markdown)
    if ext == "txt" or mime.startswith("text/plain"):
        return _wrap("native_text", parse_text)
    if ext in ("png", "jpg", "jpeg", "webp") or mime.startswith("image/"):
        return ParserAdapter(name="native_image", parse=_image)
    raise ValueError("Unsupported file type")
