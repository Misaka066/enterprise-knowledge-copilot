import unittest
import uuid
from unittest.mock import AsyncMock, patch

from app.ingestion.base import ParsedDocument
from app.ingestion.parsers.pdf import (
    _body_size,
    _heading_level,
    _order_blocks_by_column,
    _table_to_markdown,
)
from app.ingestion.registry import select_parser
from app.observability.budget import BudgetedOcr, BudgetedVision
from app.providers.openai_compatible import OpenAICompatibleOcr, OpenAICompatibleVision, _image_mime
from app.providers.registry import get_ocr_provider, get_vision_provider
from app.services.settings_service import _normalize, default_settings


class PdfLayoutHelpersTest(unittest.TestCase):
    def test_body_size_picks_most_frequent(self) -> None:
        self.assertEqual(10.0, _body_size([10, 10, 10, 20, 16]))

    def test_heading_level_scales_with_font_ratio(self) -> None:
        self.assertEqual(1, _heading_level(20, 10))   # 2.0x -> 一级
        self.assertEqual(1, _heading_level(16, 10))   # 1.6x -> 一级
        self.assertEqual(2, _heading_level(15, 10))   # 1.5x -> 二级
        self.assertEqual(2, _heading_level(13, 10))   # 1.3x -> 二级
        self.assertEqual(3, _heading_level(12, 10))   # 1.2x -> 三级
        self.assertIsNone(_heading_level(11, 10))     # 1.1x -> 正文
        self.assertIsNone(_heading_level(10, 0))      # 无正文基准

    def test_order_blocks_by_column_fixes_two_column_interleave(self) -> None:
        # 双栏:左栏 x0=50,右栏 x0=350,页宽 600。应先左栏上下、再右栏上下。
        blocks = [
            {"x0": 350, "y0": 10, "text": "R1"},
            {"x0": 50, "y0": 100, "text": "L2"},
            {"x0": 50, "y0": 10, "text": "L1"},
            {"x0": 350, "y0": 100, "text": "R2"},
        ]
        ordered = [b["text"] for b in _order_blocks_by_column(blocks, 600)]
        self.assertEqual(["L1", "L2", "R1", "R2"], ordered)

    def test_order_blocks_single_column_sorts_by_reading_order(self) -> None:
        blocks = [
            {"x0": 50, "y0": 100, "text": "B"},
            {"x0": 55, "y0": 10, "text": "A"},
        ]
        ordered = [b["text"] for b in _order_blocks_by_column(blocks, 600)]
        self.assertEqual(["A", "B"], ordered)

    def test_table_to_markdown_renders_header_and_rows(self) -> None:
        md = _table_to_markdown([["项目", "金额"], ["交通费", "100"], ["住宿", "800"]])
        self.assertEqual(
            "| 项目 | 金额 |\n| --- | --- |\n| 交通费 | 100 |\n| 住宿 | 800 |",
            md,
        )

    def test_table_to_markdown_empty_returns_blank(self) -> None:
        self.assertEqual("", _table_to_markdown([["", ""]]))


class ParserProfileRoutingTest(unittest.TestCase):
    def test_pdf_adapter_passes_profile_to_parse_pdf(self) -> None:
        captured = {}

        def fake_parse_pdf(data, *, profile):
            captured["profile"] = profile
            return ParsedDocument(blocks=[], page_count=0)

        with patch("app.ingestion.registry.parse_pdf", side_effect=fake_parse_pdf):
            adapter = select_parser("report.pdf", "application/pdf", profile="high_accuracy")
            self.assertEqual("native_pdf", adapter.name)
            adapter.parse(b"%PDF", "report.pdf")

        self.assertEqual("high_accuracy", captured["profile"])


class VisionOcrProviderRegistryTest(unittest.TestCase):
    def test_image_mime_inference(self) -> None:
        self.assertEqual("image/png", _image_mime("a.PNG"))
        self.assertEqual("image/webp", _image_mime("a.webp"))
        self.assertEqual("image/jpeg", _image_mime("a.jpg"))

    def test_openai_vision_and_ocr_reuse_llm_credentials(self) -> None:
        runtime = {
            "vision_provider": "openai",
            "ocr_provider": "api",
            "llm_base_url": "https://gw.example.com/v1/",
            "llm_api_key": "sk-test",
            "llm_model": "gpt-4o",
            "provider_resilience_enabled": False,
        }
        vision = get_vision_provider(runtime)
        ocr = get_ocr_provider(runtime)

        self.assertIsInstance(vision, BudgetedVision)
        self.assertIsInstance(vision.delegate, OpenAICompatibleVision)
        self.assertIsInstance(ocr, BudgetedOcr)
        self.assertIsInstance(ocr.delegate, OpenAICompatibleOcr)
        self.assertEqual("https://gw.example.com/v1", vision.delegate.base_url)
        self.assertEqual("gpt-4o", ocr.delegate.model)

    def test_unknown_vision_and_ocr_still_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsupported vision provider"):
            get_vision_provider({"vision_provider": "bogus"})
        with self.assertRaisesRegex(ValueError, "Unsupported OCR provider"):
            get_ocr_provider({"ocr_provider": "bogus"})


class SettingsNormalizationTest(unittest.TestCase):
    def test_invalid_vision_ocr_provider_falls_back_to_default(self) -> None:
        values = default_settings()
        values["vision_provider"] = "bogus"
        values["ocr_provider"] = "also-bogus"
        normalized = _normalize(values)
        self.assertEqual("dev", normalized["vision_provider"])
        self.assertEqual("dev", normalized["ocr_provider"])

    def test_valid_vision_ocr_provider_preserved(self) -> None:
        values = default_settings()
        values["vision_provider"] = "openai"
        values["ocr_provider"] = "api"
        normalized = _normalize(values)
        self.assertEqual("openai", normalized["vision_provider"])
        self.assertEqual("api", normalized["ocr_provider"])


PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
)


class _FakeIngestionSession:
    def __init__(self, version):
        self.version = version
        self.added = []

    async def get(self, model, object_id):
        from app.models.document import DocumentVersion

        if model is DocumentVersion and object_id == self.version.id:
            return self.version
        return None

    async def scalar(self, statement):
        return None

    async def execute(self, statement):
        return None

    async def flush(self):
        return None

    def add(self, item):
        self.added.append(item)


class AssetEnrichmentTest(unittest.IsolatedAsyncioTestCase):
    async def test_image_block_enriched_with_dev_vision_and_ocr_when_enabled(self) -> None:
        import tempfile
        from pathlib import Path

        from app.models.chunk import Chunk
        from app.models.document import Document, DocumentVersion
        from app.ingestion.pipeline import run_ingestion

        runtime = {
            **default_settings(),
            "llm_provider": "dev",
            "llm_model": "dev-llm",
            "embedding_provider": "dev",
            "embedding_model": "dev-embedding",
            "rerank_provider": "none",
            "vision_provider": "dev",
            "ocr_provider": "dev",
            "enable_llm_contextualizer": False,
            "enable_vision_fallback": True,
            "raw_document_trusted_boundary": True,
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "diagram.png"
            file_path.write_bytes(PNG_BYTES)
            document = Document(
                id=uuid.uuid4(),
                knowledge_base_id=uuid.uuid4(),
                filename="diagram.png",
                mime_type="image/png",
                current_version_id=uuid.uuid4(),
            )
            version = DocumentVersion(
                id=document.current_version_id,
                document_id=document.id,
                version_no=1,
                file_path=str(file_path),
                is_current=True,
            )
            db = _FakeIngestionSession(version)

            with patch(
                "app.ingestion.pipeline.get_effective_settings",
                new=AsyncMock(return_value=runtime),
            ):
                await run_ingestion(db, document, version_id=version.id)

        chunks = [item for item in db.added if isinstance(item, Chunk)]
        self.assertEqual(1, len(chunks))
        # 占位文本被 Dev 视觉描述 + OCR 文本取代(开关关闭时不会发生)。
        self.assertIn("图片描述", chunks[0].content)
        self.assertIn("OCR占位文本", chunks[0].content)
        self.assertIn("vision", chunks[0].parser_name)


if __name__ == "__main__":
    unittest.main()
