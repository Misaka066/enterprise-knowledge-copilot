"""Automatic PDF routing, quality gates, and MinerU contract tests."""

from __future__ import annotations

import base64
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from app.config import settings
from app.ingestion.base import Block, ChunkDraft, ParsedDocument
from app.ingestion.mineru_client import MineruParseResult, MineruUnavailable, _normalize
from app.ingestion.pipeline import (
    _materialize_mineru_payload,
    _persist_assets_chunks_stage,
    _prepare_document,
)
from app.ingestion.preflight import preflight_pdf
from app.ingestion.quality import evaluate_parsed_document
from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.models.document_asset import DocumentAsset

try:
    import fitz

    _HAS_FITZ = True
except ImportError:  # pragma: no cover
    fitz = None
    _HAS_FITZ = False


PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
)


def _pdf_with_text(text: str = "这是一份普通文本 PDF，用于自动路由测试。") -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), text, fontsize=12)
    data = doc.tobytes()
    doc.close()
    return data


def _pdf_with_image_only() -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(page.rect, stream=PNG_BYTES)
    data = doc.tobytes()
    doc.close()
    return data


def _pdf_with_two_columns() -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_textbox(
        fitz.Rect(48, 80, 270, 600),
        "左栏正文。" * 80,
        fontsize=10,
    )
    page.insert_textbox(
        fitz.Rect(325, 80, 547, 600),
        "右栏正文。" * 80,
        fontsize=10,
    )
    data = doc.tobytes()
    doc.close()
    return data


@unittest.skipUnless(_HAS_FITZ, "PyMuPDF not installed")
class PdfPreflightRoutingTest(unittest.TestCase):
    def test_plain_text_pdf_stays_on_native_route(self) -> None:
        result = preflight_pdf(_pdf_with_text())

        self.assertEqual("native_pdf", result.route)
        self.assertEqual((), result.critical_pages)
        self.assertEqual((), result.complex_pages)
        quality = evaluate_parsed_document(
            result.parsed, expected_pages=result.page_count, preflight=result
        )
        self.assertEqual("passed", quality.status)

    def test_one_image_page_upgrades_whole_document_to_vlm_route(self) -> None:
        result = preflight_pdf(_pdf_with_image_only())

        self.assertEqual("mineru_vlm", result.route)
        self.assertEqual((1,), result.critical_pages)
        self.assertIn("image_only", result.route_reasons)

    def test_two_overlapping_columns_upgrade_to_pipeline(self) -> None:
        result = preflight_pdf(_pdf_with_two_columns())

        self.assertEqual("mineru_pipeline", result.route)
        self.assertIn("multi_column", result.route_reasons)

    def test_non_paginated_documents_do_not_fail_page_coverage(self) -> None:
        parsed = ParsedDocument(
            blocks=[Block(text="Markdown content", parser_name="native_markdown")],
            parser_name="native_markdown",
        )

        quality = evaluate_parsed_document(parsed)

        self.assertEqual("passed", quality.status)
        self.assertEqual(1.0, quality.metrics["page_coverage"])

    def test_quality_gate_rejects_non_monotonic_pdf_pages(self) -> None:
        quality = evaluate_parsed_document(
            ParsedDocument(
                blocks=[Block(text="page two", page=2), Block(text="page one", page=1)],
                page_count=2,
            ),
            expected_pages=2,
        )

        self.assertEqual("failed", quality.status)
        self.assertIn("page_order_not_monotonic", quality.hard_failures)


class MineruContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_client_returns_structured_unavailable_error(self) -> None:
        from app.ingestion.mineru_client import MineruClient

        with self.assertRaises(MineruUnavailable):
            await MineruClient({"mineru_enabled": False}).parse(
                b"%PDF", filename="x.pdf", mode="pipeline", idempotency_key="test"
            )

    def test_canonical_payload_preserves_page_bbox_and_confidence(self) -> None:
        result = _normalize(
            {
                "request_id": "req-1",
                "engine": "mineru_pipeline",
                "engine_version": "3.x",
                "page_count": 2,
                "blocks": [
                    {
                        "page": 2,
                        "type": "table",
                        "text": "| A | B |",
                        "bbox": [1, 2, 3, 4],
                        "confidence": 0.87,
                        "source_ref": "table-1",
                    }
                ],
                "assets": [],
            },
            filename="x.pdf",
        )

        block = result.parsed.blocks[0]
        self.assertEqual(2, block.page)
        self.assertEqual([1, 2, 3, 4], block.bbox)
        self.assertEqual(0.87, block.confidence)
        self.assertEqual("mineru_pipeline", result.engine)

    def test_inline_artifact_is_materialized_under_version_artifact_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path, metadata = _materialize_mineru_payload(
                {
                    "file_ref": "nested/result.json",
                    "content_base64": base64.b64encode(b'{"ok":true}').decode("ascii"),
                },
                artifact_root=Path(tmp_dir) / "version-artifacts",
                fallback_path=Path(tmp_dir, "source.pdf").as_posix(),
            )

            self.assertTrue(Path(path).is_file())
            self.assertEqual(b'{"ok":true}', Path(path).read_bytes())
            self.assertEqual("nested/result.json", metadata["service_file_ref"])


class _PrepareSession:
    async def get(self, *_args, **_kwargs):
        return None


class _CaptureSession:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, item: object) -> None:
        self.added.append(item)

    async def execute(self, _statement):
        return None

    async def flush(self) -> None:
        return None


class MineruArtifactContainmentTest(unittest.TestCase):
    """M3 回归:服务返回的 file_ref 只在上传根目录内可信。"""

    def test_service_file_ref_outside_upload_root_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            upload_root = Path(tmp_dir) / "uploads"
            upload_root.mkdir()
            outside = Path(tmp_dir) / "app.env"
            outside.write_text("SECRET=1")
            fallback = str(upload_root / "source.pdf")
            with patch.object(settings, "upload_dir", str(upload_root)):
                path, metadata = _materialize_mineru_payload(
                    {"file_ref": str(outside)},
                    artifact_root=upload_root / "artifacts",
                    fallback_path=fallback,
                )
            self.assertEqual(fallback, path)
            self.assertTrue(metadata.get("artifact_ref_rejected"))

    def test_service_file_ref_inside_upload_root_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            upload_root = Path(tmp_dir) / "uploads"
            inside = upload_root / "kb" / "artifact.jpg"
            inside.parent.mkdir(parents=True)
            inside.write_bytes(b"jpeg")
            with patch.object(settings, "upload_dir", str(upload_root)):
                path, _ = _materialize_mineru_payload(
                    {"file_ref": str(inside)},
                    artifact_root=upload_root / "artifacts",
                    fallback_path=str(upload_root / "source.pdf"),
                )
            self.assertEqual(str(inside.resolve()), path)


class MineruAssetDedupTest(unittest.IsolatedAsyncioTestCase):
    """M2 回归:已落盘的 MinerU 资产不得再被占位资产覆盖。"""

    async def test_materialized_mineru_asset_is_linked_not_duplicated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            version_file = Path(tmp_dir) / "doc.pdf"
            version_file.write_bytes(b"%PDF-1.4")
            document = Document(
                id=uuid.uuid4(),
                knowledge_base_id=uuid.uuid4(),
                filename="doc.pdf",
                mime_type="application/pdf",
            )
            version = DocumentVersion(
                id=uuid.uuid4(),
                document_id=document.id,
                version_no=1,
                file_path=str(version_file),
                file_hash="hash",
                parser_profile="auto",
            )
            parsed = ParsedDocument(
                blocks=[],
                page_count=1,
                parser_name="mineru_pipeline",
                metadata={
                    "mineru_assets": [
                        {
                            "asset_type": "image",
                            "file_ref": "images/x.jpg",
                            "source_ref": "images/x.jpg",
                            "content_base64": base64.b64encode(b"real-jpeg-bytes").decode("ascii"),
                        }
                    ],
                    "mineru_artifacts": [],
                },
            )
            draft = ChunkDraft(
                seq=0,
                content="image asset",
                heading_path="",
                page_from=1,
                page_to=1,
                char_start=0,
                char_end=11,
                token_count=3,
                block_type="image",
                asset_ref="images/x.jpg",
                source_ref="images/x.jpg",
                parser_name="mineru_pipeline",
            )
            session = _CaptureSession()
            await _persist_assets_chunks_stage(
                session,
                document=document,
                version=version,
                parsed=parsed,
                drafts=[draft],
                signatures=["sig"],
                contextual_texts=["ctx"],
                vectors=[[0.0]],
                file_fingerprint="f",
                parser_fingerprint="p",
                context_fingerprint="c",
                embedding_fingerprint="e",
                previous_by_signature={},
            )

            assets = [item for item in session.added if isinstance(item, DocumentAsset)]
            chunks = [item for item in session.added if isinstance(item, Chunk)]
            self.assertEqual(1, len(assets), "同一 MinerU 图片只应有一条资产记录")
            self.assertTrue(Path(assets[0].file_path).is_file(), "资产必须指向真实落盘文件")
            self.assertEqual(1, len(chunks))
            self.assertEqual(assets[0].id, chunks[0].asset_id)


@unittest.skipUnless(_HAS_FITZ, "PyMuPDF not installed")
class PipelineRouteIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_auto_route_uses_mineru_for_critical_pdf_and_records_summary(self) -> None:
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="scan.pdf",
            mime_type="application/pdf",
        )
        version = DocumentVersion(
            id=uuid.uuid4(),
            document_id=document.id,
            version_no=1,
            file_path="scan.pdf",
            file_hash="hash",
            parser_profile="auto",
        )
        mineru_result = MineruParseResult(
            parsed=ParsedDocument(
                blocks=[
                    Block(
                        text="OCR text",
                        page=1,
                        parser_name="mineru_vlm",
                        confidence=0.9,
                    )
                ],
                page_count=1,
                parser_name="mineru_vlm",
            ),
            engine="mineru_vlm",
            engine_version="3.x",
            request_id="req-1",
            artifacts=[],
        )
        runtime = {
            "mineru_enabled": True,
            "mineru_service_url": "http://mineru:8090",
            "enable_vision_fallback": False,
        }

        with (
            patch("app.ingestion.pipeline.MineruClient.parse", new=AsyncMock(return_value=mineru_result)),
            patch("app.ingestion.pipeline.enrich_assets", new=AsyncMock()),
        ):
            preparation = await _prepare_document(
                _PrepareSession(), document, version, _pdf_with_image_only(), runtime
            )

        self.assertEqual("mineru_vlm", preparation.parsed.parser_name)
        self.assertEqual("mineru_vlm", version.parser_name)
        self.assertEqual("mineru_vlm", version.parse_metadata["selected_engine"])
        self.assertEqual([1], version.parse_metadata["critical_pages"])
        self.assertEqual("degraded", version.parse_metadata["quality_status"])

    async def test_image_placeholder_uses_mineru_only_as_quality_fallback(self) -> None:
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="scan.png",
            mime_type="image/png",
        )
        version = DocumentVersion(
            id=uuid.uuid4(),
            document_id=document.id,
            version_no=1,
            file_path="scan.png",
            file_hash="hash",
            parser_profile="auto",
        )
        mineru_result = MineruParseResult(
            parsed=ParsedDocument(
                blocks=[Block(text="图片中的文字", page=1, parser_name="mineru_vlm")],
                page_count=1,
                parser_name="mineru_vlm",
            ),
            engine="mineru_vlm",
            engine_version="3.x",
            request_id="req-image",
            artifacts=[],
        )
        runtime = {"mineru_enabled": True, "enable_vision_fallback": False}

        with (
            patch("app.ingestion.pipeline.MineruClient.parse", new=AsyncMock(return_value=mineru_result)) as parse,
            patch("app.ingestion.pipeline.enrich_assets", new=AsyncMock()),
        ):
            preparation = await _prepare_document(
                _PrepareSession(), document, version, PNG_BYTES, runtime
            )

        parse.assert_awaited_once()
        self.assertEqual("mineru_vlm", preparation.parsed.parser_name)
        self.assertIn("mineru_image_fallback", preparation.parsed.warnings)


if __name__ == "__main__":
    unittest.main()
