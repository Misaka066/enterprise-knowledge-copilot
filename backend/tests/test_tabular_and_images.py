"""G-05 spreadsheets and CSV; Q-04 inline screenshots and images without text."""

import datetime as dt
import io
import unittest
import uuid
from unittest.mock import AsyncMock, patch

import docx
from arq import Retry
from openpyxl import Workbook
from PIL import Image

from app.ingestion import parsers
from app.ingestion.base import PermanentIngestionError
from app.ingestion.chunker import chunk_document
from app.ingestion.enrich import enrich_assets
from app.ingestion.parsers import tabular
from app.ingestion.parsers.csv import parse_csv
from app.ingestion.parsers.docx import parse_docx
from app.ingestion.parsers.xlsx import parse_xlsx
from app.ingestion.quality import evaluate_parsed_document
from app.ingestion.registry import select_parser
from app.ingestion.upload_security import UnsafeUpload, scan_upload
from app.models.document import Document, DocumentVersion
from app.models.ingest_job import IngestJob
from app.providers.base import LLMResult
from app.worker.tasks import ingest_document
from tests.test_job_version_consistency import WorkerSession

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _xlsx(build) -> bytes:
    workbook = Workbook()
    build(workbook)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _assets_sheet(workbook) -> None:
    sheet = workbook.active
    sheet.title = "资产清单"
    sheet.append(["资产编号", "类别", "领用人部门", "购置日期", "折旧率", "说明"])
    sheet.append(["IT-001", "笔记本", "财务部", dt.datetime(2026, 3, 1), 0.2, "含 | 竖线"])
    sheet.append(["IT-002", "显示器", None, dt.datetime(2026, 3, 2, 9, 30), 0.125, "多行\n说明"])
    sheet.append([None, None, None, None, None, None])
    sheet.append(["IT-003", "打印机", "行政部", None, 1.0, "=1+1 公式文本"])
    # "类别" merged over two rows: the second row inherits it.
    sheet.merge_cells("B2:B3")
    sheet["E2"].number_format = "0%"
    sheet["E3"].number_format = "0.0%"
    hidden = workbook.create_sheet("工资（隐藏）")
    hidden.append(["姓名", "工资"])
    hidden.sheet_state = "hidden"


class XlsxParserTest(unittest.TestCase):
    def test_visible_sheet_becomes_a_header_repeating_table(self) -> None:
        parsed = parse_xlsx(_xlsx(_assets_sheet))
        # The formula was never calculated by Excel: no cached value to show.
        self.assertEqual(
            ["xlsx_hidden_sheets_skipped:1", "xlsx_formulas_without_cached_value:1"], parsed.warnings
        )
        self.assertEqual(1, len(parsed.blocks))
        block = parsed.blocks[0]
        self.assertEqual("table", block.block_type)
        self.assertEqual(["资产清单"], block.heading_path)
        self.assertEqual(
            [
                "| 资产编号 | 类别 | 领用人部门 | 购置日期 | 折旧率 | 说明 |",
                "| IT-001 | 笔记本 | 财务部 | 2026-03-01 | 20% | 含 \\| 竖线 |",
                "| IT-002 | 笔记本 |  | 2026-03-02 09:30 | 12.5% | 多行 说明 |",
                "| IT-003 | 打印机 | 行政部 |  | 1 |  |",
            ],
            block.text.splitlines(),
        )
        self.assertEqual({"row_start": 2, "row_end": 5, "sheet_index": 0}, {
            key: block.metadata[key] for key in ("row_start", "row_end", "sheet_index")
        })
        self.assertNotIn("工资", block.text)
        self.assertEqual("native_xlsx", select_parser("资产.xlsx", XLSX_MIME).name)

    def test_long_sheet_splits_into_segments_that_each_repeat_the_header(self) -> None:
        def build(workbook):
            sheet = workbook.active
            sheet.title = "工单"
            sheet.append(["工单号", "问题", "处理人"])
            for index in range(120):
                sheet.append([f"T-{index:04d}", f"第 {index} 号问题：VPN 无法连接", "值班工程师"])

        parsed = parse_xlsx(_xlsx(build))
        self.assertGreater(len(parsed.blocks), 3)
        for block in parsed.blocks:
            lines = block.text.splitlines()
            self.assertEqual("| 工单号 | 问题 | 处理人 |", lines[0])
            self.assertLessEqual(len(block.text), tabular.SEGMENT_CHARS + 80)
        rows = [line for block in parsed.blocks for line in block.text.splitlines()[1:]]
        self.assertEqual(120, len(rows))
        self.assertEqual(121, parsed.blocks[-1].metadata["row_end"])
        drafts = chunk_document(parsed, max_tokens=500, overlap_tokens=80)
        self.assertEqual(len(parsed.blocks), len(drafts))
        self.assertTrue(all(draft.content.startswith("| 工单号 |") for draft in drafts))
        quality = evaluate_parsed_document(parsed)
        self.assertEqual("passed", quality.status, quality)

    def test_limits_cut_rows_and_columns_with_counted_warnings(self) -> None:
        def build(workbook):
            sheet = workbook.active
            for row in range(12):
                sheet.append([f"r{row}c{column}" for column in range(8)])

        with (
            patch.object(parsers.xlsx, "MAX_ROWS", 5),
            patch.object(parsers.xlsx, "MAX_COLUMNS", 4),
        ):
            parsed = parse_xlsx(_xlsx(build))
        self.assertEqual(["xlsx_rows_truncated:1", "xlsx_columns_truncated:1"], parsed.warnings)
        rows = [line for block in parsed.blocks for line in block.text.splitlines()]
        self.assertIn("| r0c0 | r0c1 | r0c2 | r0c3 |", rows)
        self.assertNotIn("r6c0", "\n".join(rows))

    def test_empty_workbook_has_no_blocks(self) -> None:
        self.assertEqual([], parse_xlsx(_xlsx(lambda workbook: None)).blocks)


class CsvParserTest(unittest.TestCase):
    def test_gb18030_semicolon_csv(self) -> None:
        data = "姓名;部门;分机\n值班台;IT;8001\n\n服务台;IT;8002\n".encode("gb18030")
        parsed = parse_csv(data)
        self.assertEqual(
            "| 姓名 | 部门 | 分机 |\n| 值班台 | IT | 8001 |\n| 服务台 | IT | 8002 |",
            parsed.blocks[0].text,
        )
        self.assertEqual("native_csv", select_parser("x.csv", "text/csv").name)

    def test_utf8_bom_and_quoted_commas(self) -> None:
        data = '\ufeff系统,地址\nVPN,"vpn.corp.example.com, 备用 vpn2"\n'.encode("utf-8")
        self.assertEqual(
            "| 系统 | 地址 |\n| VPN | vpn.corp.example.com, 备用 vpn2 |",
            parse_csv(data).blocks[0].text,
        )


class TabularUploadTest(unittest.TestCase):
    def test_xlsx_and_csv_are_accepted_with_their_content_checked(self) -> None:
        self.assertEqual(XLSX_MIME, scan_upload("a.xlsx", XLSX_MIME, _xlsx(_assets_sheet)).mime_type)
        self.assertEqual("text/csv", scan_upload("a.csv", "application/vnd.ms-excel", b"a,b\n1,2\n").mime_type)
        self.assertEqual("text/csv", scan_upload("a.csv", "", "列,值\n".encode("gb18030")).mime_type)

    def test_mismatched_or_broken_spreadsheets_are_refused(self) -> None:
        docx_buffer = io.BytesIO()
        docx.Document().save(docx_buffer)
        cases = [
            ("a.xlsx", docx_buffer.getvalue(), "xlsx_structure_invalid"),
            ("a.xlsx", b"PK\x03\x04not a zip", "xlsx_structure_invalid"),
            ("a.xlsx", b"%PDF-1.7", "mime_mismatch"),
            ("a.docx", _xlsx(_assets_sheet), "docx_structure_invalid"),
            ("a.csv", b"\xff\xfe\x00\xd8broken", "text_encoding_invalid"),
        ]
        for filename, data, code in cases:
            with self.subTest(filename=filename, code=code), self.assertRaises(UnsafeUpload) as raised:
                scan_upload(filename, "", data)
            self.assertEqual(code, raised.exception.code)


def _png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10)).save(buffer, format="PNG")
    return buffer.getvalue()


def _docx_with_screenshots(count: int) -> bytes:
    document = docx.Document()
    document.add_paragraph("1. 打开 VPN 客户端。")
    for _ in range(count):
        document.add_picture(io.BytesIO(_png_bytes()))
    document.add_paragraph("2. 点击连接。")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


class RecordingVision:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str]] = []

    async def describe_image(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        self.calls.append((len(image_bytes), filename))
        return LLMResult(content="VPN 客户端设置界面，服务器地址栏已填写。")

    async def extract_text(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        raise AssertionError("inline screenshots use one vision call, no OCR")


class InlineScreenshotEnrichmentTest(unittest.IsolatedAsyncioTestCase):
    async def _enrich(self, data: bytes, *, budget: int):
        parsed = parse_docx(data)
        vision = RecordingVision()
        with (
            patch("app.ingestion.enrich.get_vision_provider", return_value=vision),
            patch("app.ingestion.enrich.get_ocr_provider", return_value=vision),
        ):
            await enrich_assets(
                parsed, data=data, filename="VPN 手册.docx", mime_type="application/docx",
                runtime_settings={"enable_vision_fallback": True, "max_vision_calls_per_document": budget},
            )
        return parsed, vision

    async def test_screenshots_are_described_within_the_budget(self) -> None:
        parsed, vision = await self._enrich(_docx_with_screenshots(3), budget=2)
        images = [block for block in parsed.blocks if block.block_type == "image"]
        described = [block for block in images if block.metadata.get("enriched")]
        self.assertEqual(2, len(vision.calls))
        self.assertTrue(all(name.startswith("docx-image-") and name.endswith(".png") for _, name in vision.calls))
        self.assertTrue(all(size > 0 for size, _ in vision.calls))
        self.assertEqual(2, len(described))
        for block in described:
            self.assertFalse(block.metadata["placeholder"])
            self.assertTrue(block.text.startswith("截图说明: VPN 客户端设置界面"))
        # The undescribed screenshot is still folded into the steps, not indexed.
        drafts = chunk_document(parsed, max_tokens=500, overlap_tokens=0)
        self.assertFalse(any("[DOCX_IMAGE]" in draft.content for draft in drafts))
        self.assertEqual(2, sum(draft.content.count("截图说明") for draft in drafts))

    async def test_vision_disabled_leaves_placeholders_alone(self) -> None:
        data = _docx_with_screenshots(1)
        parsed = parse_docx(data)
        vision = RecordingVision()
        with patch("app.ingestion.enrich.get_vision_provider", return_value=vision):
            await enrich_assets(
                parsed, data=data, filename="a.docx", mime_type="application/docx",
                runtime_settings={"enable_vision_fallback": False},
            )
        self.assertEqual([], vision.calls)


class PermanentFailureTest(unittest.IsolatedAsyncioTestCase):
    async def _run(self, error: Exception):
        document_id = uuid.uuid4()
        version = DocumentVersion(id=uuid.uuid4(), document_id=document_id, version_no=1, is_current=False)
        document = Document(
            id=document_id, knowledge_base_id=uuid.uuid4(), filename="diagram.png", status="pending",
        )
        job = IngestJob(
            id=uuid.uuid4(), document_id=document_id, document_version_id=version.id,
            type="ingest", status="pending", progress=0, attempts=0,
        )
        session = WorkerSession(document, [version], [job])
        with (
            patch("app.worker.tasks.SessionLocal", return_value=session),
            patch("app.worker.tasks.run_ingestion", new=AsyncMock(side_effect=error)),
        ):
            result = await ingest_document({"job_try": 1}, str(job.id))
        return result, job, document

    async def test_vision_required_fails_once_without_retry(self) -> None:
        result, job, document = await self._run(PermanentIngestionError("vision_required", "图片没有可用的 OCR 或视觉结果"))
        self.assertEqual({"status": "failed", "job_id": str(job.id), "reason": "vision_required"}, result)
        self.assertEqual("failed", job.status)
        self.assertFalse(job.retryable)
        self.assertTrue(job.error.startswith("vision_required: "))
        self.assertEqual("failed", document.status)

    async def test_other_failures_still_retry(self) -> None:
        with self.assertRaises(Retry):
            await self._run(RuntimeError("empty chunk result, please check parse quality"))


if __name__ == "__main__":
    unittest.main()
