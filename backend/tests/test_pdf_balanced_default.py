"""Q-02: the local PDF route parses like balanced, and a flat parse of a structured PDF is flagged."""

import unittest
from types import SimpleNamespace

try:
    import fitz  # PyMuPDF

    _HAS_FITZ = True
except ImportError:  # pragma: no cover
    fitz = None
    _HAS_FITZ = False

from app.config import settings
from app.ingestion.base import Block, ParsedDocument
from app.ingestion.parsers.pdf import parse_pdf
from app.ingestion.preflight import preflight_pdf
from app.ingestion.quality import (
    STRUCTURE_NOT_EXTRACTED,
    evaluate_parsed_document,
    structure_not_extracted,
)
from app.services.settings_service import get_parser_profile

LEFT = ["左栏第一段：报销需提交发票原件。", "左栏第二段：差旅按标准执行。", "左栏第三段：超标需审批。"]
RIGHT = ["右栏第一段：采购需三家比价。", "右栏第二段：合同需法务审核。", "右栏第三段：付款需财务复核。"]


def _structured_pdf() -> bytes:
    from tests.test_pdf_real import _build_pdf

    return _build_pdf()


def _two_column_pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    # One text box per column, as a two-column layout is authored.
    page.insert_textbox(fitz.Rect(50, 80, 270, 400), "\n\n".join(LEFT), fontsize=10, fontname="china-s")
    page.insert_textbox(fitz.Rect(320, 80, 545, 400), "\n\n".join(RIGHT), fontsize=10, fontname="china-s")
    data = doc.tobytes()
    doc.close()
    return data


@unittest.skipUnless(_HAS_FITZ, "PyMuPDF not installed")
class BalancedLocalRouteTest(unittest.TestCase):
    def test_auto_parses_headings_and_tables_like_balanced(self) -> None:
        data = _structured_pdf()
        auto = parse_pdf(data, profile="auto")
        balanced = parse_pdf(data, profile="balanced")
        self.assertEqual(
            [(block.text, block.heading_path, block.block_type) for block in balanced.blocks],
            [(block.text, block.heading_path, block.block_type) for block in auto.blocks],
        )
        self.assertTrue(any(block.heading_path for block in auto.blocks))
        self.assertTrue(any(block.block_type == "table" for block in auto.blocks))

    def test_fast_stays_flat(self) -> None:
        fast = parse_pdf(_structured_pdf(), profile="fast")
        self.assertFalse(any(block.heading_path for block in fast.blocks))
        self.assertFalse(any(block.block_type == "table" for block in fast.blocks))

    def test_preflight_native_blocks_are_the_balanced_parse(self) -> None:
        # These blocks serve the local route and the MinerU-unavailable fallback.
        preflight = preflight_pdf(_structured_pdf())
        self.assertTrue(any(block.heading_path for block in preflight.parsed.blocks))
        self.assertTrue(any(block.block_type == "table" for block in preflight.parsed.blocks))

    def test_two_columns_read_column_by_column(self) -> None:
        data = _two_column_pdf()
        for parsed in (parse_pdf(data, profile="auto"), preflight_pdf(data).parsed):
            text = "\n".join(block.text for block in parsed.blocks)
            positions = [text.index(line) for line in LEFT + RIGHT]
            self.assertEqual(sorted(positions), positions, text)


class StructureNotExtractedTest(unittest.TestCase):
    @staticmethod
    def _preflight(**page):
        signal = SimpleNamespace(**{"table_detected": False, "column_count": 1, **page})
        return SimpleNamespace(
            pages=(signal,), page_count=1, critical_pages=(), complex_pages=(),
        )

    def test_flag_needs_a_structured_scan_and_a_flat_parse(self) -> None:
        flat = [Block(text="正文", page=1)]
        headed = [Block(text="正文", page=1, heading_path=["第一章"])]
        table = [Block(text="| a | b |", page=1, block_type="table")]
        tables = self._preflight(table_detected=True)
        columns = self._preflight(column_count=2)
        self.assertTrue(structure_not_extracted(flat, tables))
        self.assertTrue(structure_not_extracted(flat, columns))
        self.assertFalse(structure_not_extracted(headed, tables))
        self.assertFalse(structure_not_extracted(table, columns))
        self.assertFalse(structure_not_extracted(flat, self._preflight()))
        self.assertFalse(structure_not_extracted(flat, None))

    def test_advisory_does_not_change_the_quality_status(self) -> None:
        parsed = ParsedDocument(
            blocks=[Block(text="报销需提交发票原件，并在月底前完成审批。", page=1)],
            page_count=1,
            parser_name="native_pdf",
        )
        with_flag = evaluate_parsed_document(
            parsed, expected_pages=1, preflight=self._preflight(table_detected=True)
        )
        without = evaluate_parsed_document(parsed, expected_pages=1, preflight=self._preflight())
        self.assertEqual((STRUCTURE_NOT_EXTRACTED,), with_flag.advisories)
        self.assertEqual((), without.advisories)
        self.assertEqual(without.status, with_flag.status)
        self.assertNotIn(STRUCTURE_NOT_EXTRACTED, with_flag.warnings)


class UploadParserProfileTest(unittest.IsolatedAsyncioTestCase):
    async def test_test_doubles_fall_back_to_the_environment(self) -> None:
        self.assertEqual(settings.parser_profile, await get_parser_profile(object()))


if __name__ == "__main__":
    unittest.main()
