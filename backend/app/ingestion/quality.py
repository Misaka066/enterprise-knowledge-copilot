"""Deterministic quality gates for normalized document parser output."""

from __future__ import annotations

from dataclasses import dataclass
import re

from app.config import settings
from app.ingestion.base import ParsedDocument
from app.ingestion.preflight import PdfPreflight
from app.ingestion.structure import (
    LIST_NUMBERING_GAP,
    TABLE_RAGGED_ROWS,
    TABLE_ROW_COUNT_MISMATCH,
    StructureReport,
    check_structure,
)

_GARBLED_RE = re.compile(r"[\ufffd]")
_NON_WORD_RE = re.compile(r"[^\w\u3400-\u9fff]+", re.UNICODE)
_DIGIT_RE = re.compile(r"\d")
POLICY_VERSION = "quality-v3"
# Structural findings that can be strong enough evidence of lost or
# misaligned content to require an owner decision; the finding itself says
# whether it is (``evidence == "loss"``), e.g. a ragged table in an authored
# markdown file is only a hint. The remaining codes are heuristics that mark
# locations for proofreading.
STATUS_AFFECTING_STRUCTURE_CODES = frozenset(
    {TABLE_RAGGED_ROWS, TABLE_ROW_COUNT_MISMATCH, LIST_NUMBERING_GAP}
)


STRUCTURE_NOT_EXTRACTED = "structure_not_extracted"


def structure_not_extracted(blocks: list, preflight: PdfPreflight | None) -> bool:
    """The pre-scan saw tables or several columns, yet the parse has no
    heading and no table: the text is there, the structure is not."""

    if preflight is None:
        return False
    structured_pages = any(
        page.table_detected or page.column_count >= 2 for page in preflight.pages
    )
    if not structured_pages:
        return False
    return not any(block.heading_path for block in blocks) and not any(
        block.block_type == "table" for block in blocks
    )


@dataclass(frozen=True)
class ParseQuality:
    status: str
    score: float
    hard_failures: tuple[str, ...]
    warnings: tuple[str, ...]
    metrics: dict[str, float]
    structure: StructureReport = StructureReport(findings=())
    # Reported on the version without changing its status (Q-02).
    advisories: tuple[str, ...] = ()

    def as_metadata(self) -> dict:
        return {
            "policy_version": POLICY_VERSION,
            "quality_status": self.status,
            "quality_score": self.score,
            "quality_metrics": self.metrics,
            "quality_hard_failures": list(self.hard_failures),
            "quality_warnings": list(self.warnings),
        }


def evaluate_parsed_document(
    parsed: ParsedDocument,
    *,
    expected_pages: int = 0,
    preflight: PdfPreflight | None = None,
) -> ParseQuality:
    blocks = [block for block in parsed.blocks if (block.text or "").strip()]
    all_text = "\n".join(block.text for block in blocks)
    garbled = len(_GARBLED_RE.findall(all_text))
    garbled_ratio = garbled / max(1, len(all_text))
    raw_pages = [int(block.page) for block in blocks]
    pages = {page for page in raw_pages if page > 0}
    page_count = expected_pages or (max(pages) if pages else 0)
    page_model = bool(
        preflight is not None
        or pages
        or parsed.parser_name.endswith("_pdf")
        or parsed.parser_name.startswith("mineru")
    )
    # DOCX/Markdown/TXT do not expose page coordinates.  They still pass the
    # same quality gate, but page coverage is not a meaningful penalty there.
    # A PDF with an expected page count keeps the strict coverage calculation.
    page_coverage = 1.0 if not page_model else len(pages) / max(1, page_count)
    confidence_values = [max(0.0, min(1.0, float(block.confidence))) for block in blocks]
    mean_confidence = sum(confidence_values) / max(1, len(confidence_values))
    ocr_blocks = [
        block
        for block in blocks
        if "ocr" in (block.parser_name or "").lower()
        or "vlm" in (block.parser_name or "").lower()
        or bool((block.metadata or {}).get("ocr_page"))
    ]
    sorted_confidence = sorted(
        max(0.0, min(1.0, float(block.confidence))) for block in ocr_blocks
    )
    p10_index = max(0, int(len(sorted_confidence) * 0.1) - 1)
    confidence_p10 = sorted_confidence[p10_index] if sorted_confidence else 1.0
    low_conf_chars = sum(
        len(block.text) for block in ocr_blocks if float(block.confidence) < 0.70
    )
    ocr_chars = sum(len(block.text) for block in ocr_blocks)
    low_conf_char_ratio = low_conf_chars / max(1, ocr_chars)
    type_coverage = min(1.0, len({block.block_type for block in blocks}) / 2)
    prose = "\n".join(
        block.text for block in blocks if block.block_type not in {"table", "chart"}
    )
    prose_compact = _NON_WORD_RE.sub("", prose)
    digit_ratio = len(_DIGIT_RE.findall(prose_compact)) / max(1, len(prose_compact))
    repeated_ratio = float(parsed.metadata.get("cleaning", {}).get("repeated_block_ratio", 0))
    provenance_coverage = (
        sum(1 for block in blocks if block.page > 0 or bool(block.source_ref))
        / max(1, len(blocks))
        if page_model
        else 1.0
    )

    hard_failures: list[str] = []
    warnings: list[str] = []
    if not blocks:
        hard_failures.append("empty_blocks")
    if page_model and page_count and any(page < 1 or page > page_count for page in raw_pages):
        hard_failures.append("invalid_page_number")
    ordered_pages = [page for page in raw_pages if page > 0]
    if any(current < previous for previous, current in zip(ordered_pages, ordered_pages[1:])):
        hard_failures.append("page_order_not_monotonic")
    if garbled_ratio > settings.parse_quality_garbled_hard_ratio:
        hard_failures.append("garbled_text")
    elif garbled_ratio > 0.01:
        warnings.append("garbled_text_detected")
    if page_model and page_coverage < 0.80:
        hard_failures.append("pdf_page_coverage_too_low")
    elif page_model and page_coverage < 0.95:
        warnings.append("pdf_page_coverage_degraded")
    if prose_compact and digit_ratio > 0.90 and len(prose_compact) < 2000:
        hard_failures.append("numeric_or_page_number_only")
    if ocr_blocks and confidence_p10 < 0.50:
        hard_failures.append("ocr_confidence_critical")
    elif ocr_blocks and confidence_p10 < 0.70:
        warnings.append("ocr_confidence_low")
    if low_conf_char_ratio > 0.20:
        hard_failures.append("ocr_low_confidence_ratio")
    if any(
        (
            "ocr" in (block.parser_name or "").lower()
            or "vlm" in (block.parser_name or "").lower()
        )
        and "confidence" not in (block.metadata or {})
        and float(block.confidence) == 1.0
        for block in blocks
    ):
        warnings.append("ocr_confidence_missing")
    if repeated_ratio > 0.60:
        hard_failures.append("duplicate_content_excessive")
    elif repeated_ratio > 0.30:
        warnings.append("duplicate_content_high")
    if provenance_coverage < 1.0:
        hard_failures.append("provenance_missing")
    if len(all_text) >= 10000 and not any(block.heading_path for block in blocks):
        warnings.append("long_document_without_sections")
    structure = check_structure(parsed, expected_pages=expected_pages if page_model else 0)
    for code in structure.loss_codes:
        if code in STATUS_AFFECTING_STRUCTURE_CODES:
            warnings.append(code)

    if preflight is not None:
        covered_text_pages = {block.page for block in blocks if block.text.strip() and block.page}
        missing_critical = [
            page for page in preflight.critical_pages if page not in covered_text_pages
        ]
        if missing_critical:
            hard_failures.append("ocr_expected_but_missing")
            warnings.append("ocr_expected_but_missing")
        if preflight.complex_pages and not any(
            block.block_type in {"table", "image", "figure", "chart"} for block in blocks
        ):
            warnings.append("complex_structure_missing")
    advisories: list[str] = []
    if structure_not_extracted(blocks, preflight):
        advisories.append(STRUCTURE_NOT_EXTRACTED)

    metrics = {
        "page_coverage": round(page_coverage, 6),
        "text_consistency": round(max(0.0, 1.0 - min(1.0, garbled_ratio * 10)), 6),
        "garbled_penalty": round(max(0.0, 1.0 - min(1.0, garbled_ratio * 20)), 6),
        "structure_coverage": round(type_coverage, 6),
        "mean_confidence": round(mean_confidence, 6),
        "confidence_p10": round(confidence_p10, 6),
        "low_confidence_character_ratio": round(low_conf_char_ratio, 6),
        "prose_digit_ratio": round(digit_ratio, 6),
        "repeated_block_ratio": round(repeated_ratio, 6),
        "provenance_coverage": round(provenance_coverage, 6),
        "structure_findings": float(len(structure.findings)),
    }
    weights = {
        "page_coverage": settings.parse_quality_weight_page_coverage,
        "text_consistency": settings.parse_quality_weight_text_consistency,
        "garbled_penalty": settings.parse_quality_weight_garbled_penalty,
        "structure_coverage": settings.parse_quality_weight_structure_coverage,
        "mean_confidence": settings.parse_quality_weight_mean_confidence,
    }
    weight_total = max(0.000001, sum(max(0.0, value) for value in weights.values()))
    score = round(
        sum(max(0.0, weight) * metrics[key] for key, weight in weights.items())
        / weight_total,
        6,
    )
    if hard_failures:
        status = "failed"
    elif warnings or score < settings.parse_quality_pass_threshold:
        status = "degraded"
    else:
        status = "passed"
    return ParseQuality(
        status=status,
        score=score,
        hard_failures=tuple(dict.fromkeys(hard_failures)),
        warnings=tuple(dict.fromkeys(warnings)),
        metrics=metrics,
        structure=structure,
        advisories=tuple(advisories),
    )
