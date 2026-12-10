"""Cheap PDF preflight and deterministic automatic parser routing.

The preflight pass intentionally uses only PyMuPDF.  It produces a native
text result that can be reused for the fast path or retained as a safe
fallback when the heavier MinerU service is unavailable.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import re

from app.config import settings
from app.ingestion.base import ParsedDocument
from app.ingestion.parsers.pdf import _parse_blocks_layout

_GARBLED_RE = re.compile(r"[\ufffd]")


@dataclass(frozen=True)
class PageSignal:
    page: int
    text_chars: int
    text_block_count: int
    image_count: int
    image_area_ratio: float
    column_count: int
    table_detected: bool
    garbled_ratio: float
    repeated_header_footer_score: float
    low_text: bool
    cross_page_table_hint: bool
    severity: str
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class PdfPreflight:
    parsed: ParsedDocument
    page_count: int
    route: str
    route_reasons: tuple[str, ...]
    critical_pages: tuple[int, ...]
    complex_pages: tuple[int, ...]
    pages: tuple[PageSignal, ...]

    @property
    def metadata(self) -> dict:
        return {
            "requested_profile": "auto",
            "selected_engine": self.route,
            "route_reasons": list(self.route_reasons),
            "critical_pages": list(self.critical_pages),
            "complex_pages": list(self.complex_pages),
            "low_text_pages": [page.page for page in self.pages if page.low_text],
            "pages": [asdict(page) for page in self.pages],
        }


def _garbled_ratio(text: str) -> float:
    if not text:
        return 0.0
    return len(_GARBLED_RE.findall(text)) / max(1, len(text))


def _column_count(blocks: list[dict], page_width: float) -> int:
    if not blocks or page_width <= 0:
        return 0
    ordered = sorted(blocks, key=lambda block: float(block.get("bbox", [0])[0]))
    if not ordered:
        return 0
    clusters: list[list[dict]] = [[ordered[0]]]
    for block in ordered[1:]:
        x = float(block.get("bbox", [0])[0])
        previous_x = float(clusters[-1][-1].get("bbox", [0])[0])
        if x - previous_x > page_width * settings.pdf_preflight_column_gap_ratio:
            clusters.append([block])
        else:
            clusters[-1].append(block)
    if len(clusters) < 2:
        return 1
    if sum(len(cluster) >= 2 for cluster in clusters) >= 2:
        return len(clusters)

    # Two columns made of one large paragraph block each are common in papers.
    # Require their vertical ranges to overlap so indented/stacked paragraphs
    # are not mistaken for a second column.
    overlapping_clusters = 1
    previous = clusters[0]
    for current in clusters[1:]:
        previous_top = min(float(block.get("bbox", [0, 0])[1]) for block in previous)
        previous_bottom = max(float(block.get("bbox", [0, 0, 0, 0])[3]) for block in previous)
        current_top = min(float(block.get("bbox", [0, 0])[1]) for block in current)
        current_bottom = max(float(block.get("bbox", [0, 0, 0, 0])[3]) for block in current)
        overlap = max(0.0, min(previous_bottom, current_bottom) - max(previous_top, current_top))
        shorter = max(1.0, min(previous_bottom - previous_top, current_bottom - current_top))
        if overlap / shorter >= 0.25:
            overlapping_clusters += 1
            previous = current
    return overlapping_clusters if overlapping_clusters >= 2 else 1


def _table_detected(page) -> bool:
    try:
        finder = page.find_tables()
        return bool(getattr(finder, "tables", []) or [])
    except Exception:  # noqa: BLE001 - optional PyMuPDF table support
        return False


def _page_signal(page, page_no: int) -> tuple[PageSignal, str, str]:
    page_dict = page.get_text("dict") or {}
    page_width = float(page_dict.get("width", 0) or 0)
    page_height = float(page_dict.get("height", 0) or 0)
    raw_blocks = list(page_dict.get("blocks", []) or [])
    text_blocks = [block for block in raw_blocks if block.get("type", 0) == 0]
    image_blocks = [block for block in raw_blocks if block.get("type", 0) == 1]
    text = "\n".join(
        "".join(span.get("text", "") for line in block.get("lines", []) for span in line.get("spans", []))
        for block in text_blocks
    ).strip()
    text_chars = len(text)
    low_text = text_chars < settings.pdf_preflight_low_text_chars
    image_area = 0.0
    page_area = max(1.0, page_width * page_height)
    for block in image_blocks:
        bbox = block.get("bbox", [0, 0, 0, 0])
        image_area += max(0.0, float(bbox[2] - bbox[0])) * max(0.0, float(bbox[3] - bbox[1]))
    image_area_ratio = min(1.0, image_area / page_area)
    table_detected = _table_detected(page)
    garbled_ratio = _garbled_ratio(text)
    columns = _column_count(text_blocks, page_width)

    reasons: list[str] = []
    critical = False
    if garbled_ratio > settings.pdf_preflight_garbled_ratio:
        critical = True
        reasons.append("garbled_text")
    if low_text and image_area_ratio >= settings.pdf_preflight_image_area_ratio:
        critical = True
        reasons.append("low_text_visual")
    if not text and image_area_ratio >= settings.pdf_preflight_image_area_ratio:
        critical = True
        reasons.append("image_only")

    complex_page = False
    if table_detected:
        complex_page = True
        reasons.append("table_detected")
    if columns >= 2:
        complex_page = True
        reasons.append("multi_column")
    if image_area_ratio >= settings.pdf_preflight_image_area_ratio:
        complex_page = True
        reasons.append("large_visual_area")

    severity = "critical" if critical else ("complex" if complex_page else "normal")
    signal = PageSignal(
        page=page_no,
        text_chars=text_chars,
        text_block_count=len(text_blocks),
        image_count=len(image_blocks),
        image_area_ratio=round(image_area_ratio, 6),
        column_count=columns,
        table_detected=table_detected,
        garbled_ratio=round(garbled_ratio, 6),
        repeated_header_footer_score=0.0,
        low_text=low_text,
        cross_page_table_hint=False,
        severity=severity,
        reasons=tuple(dict.fromkeys(reasons)),
    )
    first_line = text.splitlines()[0].strip() if text.splitlines() else ""
    last_line = text.splitlines()[-1].strip() if text.splitlines() else ""
    return signal, first_line, last_line


def _failed_page_signal(page_no: int) -> tuple[PageSignal, str, str]:
    """Represent a page that PyMuPDF could not inspect as critical."""

    return (
        PageSignal(
            page=page_no,
            text_chars=0,
            text_block_count=0,
            image_count=0,
            image_area_ratio=0.0,
            column_count=0,
            table_detected=False,
            garbled_ratio=0.0,
            repeated_header_footer_score=0.0,
            low_text=True,
            cross_page_table_hint=False,
            severity="critical",
            reasons=("page_read_failed",),
        ),
        "",
        "",
    )


def preflight_pdf(data: bytes) -> PdfPreflight:
    """Scan a PDF once and choose the whole-document parser route."""
    try:
        import fitz  # PyMuPDF
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("解析 PDF 需要 PyMuPDF,请安装:pip install pymupdf") from exc

    doc = fitz.open(stream=data, filetype="pdf")
    try:
        page_count = doc.page_count
        try:
            # The local route and the MinerU-unavailable fallback both serve
            # these blocks: headings, tables and column order, not raw text (Q-02).
            native_blocks, _ = _parse_blocks_layout(doc, flag_low_text=False)
        except Exception:  # noqa: BLE001 - keep routing even for a damaged page
            native_blocks = []
        parsed = ParsedDocument(
            blocks=native_blocks,
            page_count=page_count,
            parser_name="native_pdf",
        )
        raw_signals: list[PageSignal] = []
        headers: list[str] = []
        footers: list[str] = []
        for page_index in range(page_count):
            try:
                signal, header, footer = _page_signal(
                    doc.load_page(page_index), page_index + 1
                )
            except Exception:  # noqa: BLE001 - a single unreadable page is critical
                signal, header, footer = _failed_page_signal(page_index + 1)
            raw_signals.append(signal)
            headers.append(header)
            footers.append(footer)

        repeated: dict[str, int] = {}
        for value in headers + footers:
            # A one-character page marker or a page number is not a useful
            # repeated header/footer signal.
            if len(value) >= 8:
                repeated[value] = repeated.get(value, 0) + 1
        signals: list[PageSignal] = []
        for index, signal in enumerate(raw_signals):
            header_score = (
                max(repeated.get(headers[index], 0), repeated.get(footers[index], 0))
                / max(1, page_count)
                if page_count > 1
                else 0.0
            )
            adjacent_table = signal.table_detected and (
                (index > 0 and raw_signals[index - 1].table_detected)
                or (index + 1 < page_count and raw_signals[index + 1].table_detected)
            )
            reasons = list(signal.reasons)
            if header_score >= settings.pdf_preflight_repeated_header_score:
                reasons.append("repeated_header_footer")
            if adjacent_table:
                reasons.append("cross_page_table")
            severity = signal.severity
            if severity == "normal" and (
                header_score >= settings.pdf_preflight_repeated_header_score
                or adjacent_table
            ):
                severity = "complex"
            signals.append(
                replace(
                    signal,
                    repeated_header_footer_score=round(header_score, 6),
                    cross_page_table_hint=adjacent_table,
                    severity=severity,
                    reasons=tuple(dict.fromkeys(reasons)),
                )
            )

        critical_pages = tuple(page.page for page in signals if page.severity == "critical")
        complex_pages = tuple(
            page.page for page in signals if page.severity in {"critical", "complex"}
        )
        route = "mineru_vlm" if critical_pages else ("mineru_pipeline" if complex_pages else "native_pdf")
        reasons = tuple(
            dict.fromkeys(reason for page in signals for reason in page.reasons)
        )
        parsed.metadata.update(
            {
                "preflight": {
                    "page_count": page_count,
                    "critical_pages": list(critical_pages),
                    "complex_pages": list(complex_pages),
                    "low_text_pages": [page.page for page in signals if page.low_text],
                },
                "low_text_pages": [page.page for page in signals if page.low_text],
                "route_reasons": list(reasons),
                "selected_engine": route,
            }
        )
        return PdfPreflight(
            parsed=parsed,
            page_count=page_count,
            route=route,
            route_reasons=reasons,
            critical_pages=critical_pages,
            complex_pages=complex_pages,
            pages=tuple(signals),
        )
    finally:
        doc.close()
