import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.api.v1.documents import list_document_assets, parse_preview, reparse
from app.config import Settings, settings
from app.ingestion.loader import load_and_parse
from app.ingestion.base import PermanentIngestionError
from app.ingestion.pipeline import run_ingestion
from app.ingestion.registry import select_parser
from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.models.document_asset import DocumentAsset
from app.models.ingest_job import IngestJob
from app.providers.dev import DevOcr, DevVision
from app.providers.registry import get_ocr_provider, get_vision_provider
from app.schemas.document import ReparseRequest
from app.schemas.settings import SettingsUpdate
from app.services.document_service import reparse_document
from app.services.settings_service import default_settings, get_public_settings


PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
)


def _dev_runtime(**overrides):
    """Keep ingestion tests independent from local provider credentials."""

    return {
        **default_settings(),
        "llm_provider": "dev",
        "llm_model": "dev-llm",
        "embedding_provider": "dev",
        "embedding_model": "dev-embedding",
        "embedding_dim": settings.embedding_dim,
        "rerank_provider": "none",
        "vision_provider": "dev",
        "ocr_provider": "dev",
        "enable_llm_contextualizer": False,
        "enable_vision_fallback": False,
        **overrides,
    }


class FakeIngestionSession:
    def __init__(self, version: DocumentVersion):
        self.version = version
        self.added = []
        self.statements = []
        self.flushed = False
        self.flush_snapshots = []

    async def get(self, model, object_id, **kwargs):
        if model is DocumentVersion and object_id == self.version.id:
            return self.version
        return None

    async def scalar(self, statement):
        return None

    async def execute(self, statement):
        self.statements.append(statement)

    async def flush(self):
        self.flushed = True
        self.flush_snapshots.append(
            (
                sum(isinstance(item, DocumentAsset) for item in self.added),
                sum(isinstance(item, Chunk) for item in self.added),
            )
        )

    def add(self, item):
        self.added.append(item)


class FakeEmbedder:
    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] * settings.embedding_dim for _ in texts]


class FakeDocumentSession:
    def __init__(
        self,
        *,
        document: Document,
        version: DocumentVersion,
        assets: list[DocumentAsset] | None = None,
        chunks: list[Chunk] | None = None,
    ):
        self.document = document
        self.version = version
        self.assets = assets or []
        self.chunks = chunks or []
        self.added = []
        self.commits = 0

    async def get(self, model, object_id, **kwargs):
        if model is Document and object_id == self.document.id:
            return self.document
        if model is DocumentVersion and object_id == self.version.id:
            return self.version
        return None

    async def scalar(self, statement):
        if "max(document_versions.version_no)" in str(statement).lower():
            return self.version.version_no
        return self.version

    async def scalars(self, statement):
        sql = str(statement).lower()
        if "document_assets" in sql:
            return self.assets
        if "chunks" in sql:
            return self.chunks
        return []

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        return None


class SettingsSession:
    def __init__(self, row=None):
        self.row = row

    async def scalar(self, statement):
        return self.row


class MultimodalExtensionTest(unittest.IsolatedAsyncioTestCase):
    def test_default_upload_extensions_include_images(self) -> None:
        config = Settings()

        self.assertIn("png", config.allowed_upload_extensions)
        self.assertIn("jpg", config.allowed_upload_extensions)
        self.assertIn("webp", config.allowed_upload_extensions)

    def test_parser_registry_routes_images_to_native_image_parser(self) -> None:
        parser = select_parser("diagram.png", "image/png", profile="fast")

        self.assertEqual("native_image", parser.name)

    def test_markdown_parser_records_image_blocks_with_metadata(self) -> None:
        parsed = load_and_parse(
            "guide.md",
            "text/markdown",
            b"# Setup\n\nBefore upload.\n\n![Flow chart](./flow.png)\n\nAfter upload.",
        )

        image_blocks = [block for block in parsed.blocks if block.block_type == "image"]
        self.assertEqual(1, len(image_blocks))
        self.assertEqual("Flow chart", image_blocks[0].metadata["alt"])
        self.assertEqual("./flow.png", image_blocks[0].asset_ref)
        self.assertEqual(["Setup"], image_blocks[0].heading_path)

    def test_image_parser_outputs_asset_backed_text_block(self) -> None:
        parsed = load_and_parse("diagram.png", "image/png", PNG_BYTES)

        self.assertEqual(1, len(parsed.blocks))
        block = parsed.blocks[0]
        self.assertEqual("image", block.block_type)
        self.assertIn("图片文件 diagram.png", block.text)
        self.assertEqual("diagram.png", block.asset_ref)
        self.assertIn("image asset", parsed.warnings[0])

    async def test_ingestion_writes_chunk_multimodal_metadata_and_asset(self) -> None:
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
            db = FakeIngestionSession(version)

            # A described image is indexed; the vision text replaces the placeholder.
            with patch(
                "app.ingestion.pipeline.get_effective_settings",
                new=AsyncMock(
                    return_value=_dev_runtime(
                        enable_vision_fallback=True, raw_document_trusted_boundary=True
                    )
                ),
            ):
                await run_ingestion(db, document, version_id=version.id)

        assets = [item for item in db.added if isinstance(item, DocumentAsset)]
        chunks = [item for item in db.added if isinstance(item, Chunk)]
        self.assertEqual(0, len(assets))
        self.assertEqual(1, len(chunks))
        self.assertEqual("image", chunks[0].block_type)
        self.assertIsNone(chunks[0].asset_id)
        self.assertIsNone(chunks[0].embedding)
        self.assertIsNone(chunks[0].fts_vector)
        self.assertEqual("native_image+vision", chunks[0].parser_name)
        self.assertNotIn("等待 OCR", chunks[0].content)
        self.assertGreater(chunks[0].parse_confidence, 0)
        self.assertTrue(chunks[0].content_hash)
        self.assertIn((0, 1), db.flush_snapshots)

    async def test_image_without_ocr_or_vision_fails_without_indexing(self) -> None:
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
            db = FakeIngestionSession(version)
            with patch(
                "app.ingestion.pipeline.get_effective_settings",
                new=AsyncMock(return_value=_dev_runtime()),
            ):
                with self.assertRaises(PermanentIngestionError) as raised:
                    await run_ingestion(db, document, version_id=version.id)

        self.assertEqual("vision_required", raised.exception.code)
        self.assertFalse([item for item in db.added if isinstance(item, Chunk)])

    async def test_parse_preview_returns_assets_chunks_warnings_and_parser(self) -> None:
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
            file_path="diagram.png",
            is_current=True,
        )
        asset = DocumentAsset(
            id=uuid.uuid4(),
            document_id=document.id,
            document_version_id=version.id,
            knowledge_base_id=document.knowledge_base_id,
            asset_type="image",
            file_path="diagram.png",
            source_ref="diagram.png",
            text="图片文件 diagram.png",
            parser_name="native_image",
            confidence=0.6,
            asset_metadata={},
        )
        chunk = Chunk(
            id=uuid.uuid4(),
            document_id=document.id,
            document_version_id=version.id,
            knowledge_base_id=document.knowledge_base_id,
            seq=0,
            content="图片文件 diagram.png",
            block_type="image",
            asset_id=asset.id,
            parser_name="native_image",
            parse_confidence=0.6,
            content_hash="hash",
        )
        db = FakeDocumentSession(document=document, version=version, assets=[asset], chunks=[chunk])

        with patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()):
            result = await parse_preview(
                document.id,
                user=SimpleNamespace(id=uuid.uuid4()),
                db=db,
            )

        self.assertEqual(document.id, result.document_id)
        self.assertEqual(1, result.asset_count)
        self.assertEqual(1, result.chunk_count)
        self.assertEqual("native_image", result.parsers[0])
        self.assertEqual("image", result.blocks[0].block_type)

    async def test_reparse_clones_current_version_with_profile(self) -> None:
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
            mime_type="text/markdown",
            current_version_id=uuid.uuid4(),
            status="indexed",
        )
        version = DocumentVersion(
            id=document.current_version_id,
            document_id=document.id,
            version_no=2,
            file_path="policy.md",
            file_hash="hash",
            size_bytes=100,
            page_count=1,
            is_current=True,
        )
        db = FakeDocumentSession(document=document, version=version)

        with patch("app.services.document_service.enqueue_reparse", new=AsyncMock()) as enqueue:
            job = await reparse_document(db, document, parser_profile="high_accuracy")

        new_version = next(item for item in db.added if isinstance(item, DocumentVersion))
        self.assertEqual("high_accuracy", new_version.parser_profile)
        self.assertEqual("reparse", job.type)
        jobs = [item for item in db.added if isinstance(item, IngestJob)]
        self.assertEqual(1, len(jobs))
        self.assertEqual(new_version.id, jobs[0].document_version_id)
        enqueue.assert_awaited_once_with(str(jobs[0].id))

    async def test_reparse_api_requires_owner_permission_and_returns_job(self) -> None:
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
            current_version_id=uuid.uuid4(),
        )
        version = DocumentVersion(id=document.current_version_id, document_id=document.id, version_no=1)
        db = FakeDocumentSession(document=document, version=version)

        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()) as permission,
            patch("app.api.v1.documents.preflight_user_budget", new=AsyncMock()),
            patch("app.api.v1.documents.document_service.reparse_document", new=AsyncMock()) as service,
        ):
            service.return_value = SimpleNamespace(
                id=uuid.uuid4(),
                document_id=document.id,
                type="reparse",
                status="pending",
                progress=0,
                error=None,
                attempts=0,
                created_at=SimpleNamespace(),
            )
            await reparse(
                document.id,
                payload=ReparseRequest(parser_profile="balanced"),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=db,
            )

        permission.assert_awaited_once()
        # finding-06: reparse mint new versions and re-evaluate governance, owner-only.
        self.assertEqual(("owner",), permission.await_args.kwargs["levels"])
        service.assert_awaited_once()

    async def test_assets_api_lists_document_assets(self) -> None:
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="diagram.png",
            current_version_id=uuid.uuid4(),
        )
        version = DocumentVersion(id=document.current_version_id, document_id=document.id, version_no=1)
        asset = DocumentAsset(
            id=uuid.uuid4(),
            document_id=document.id,
            document_version_id=version.id,
            knowledge_base_id=document.knowledge_base_id,
            asset_type="image",
            file_path="diagram.png",
            source_ref="diagram.png",
            text="图片文件 diagram.png",
            parser_name="native_image",
            confidence=0.6,
            asset_metadata={},
        )
        db = FakeDocumentSession(document=document, version=version, assets=[asset])

        with patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()):
            result = await list_document_assets(
                document.id,
                user=SimpleNamespace(id=uuid.uuid4()),
                db=db,
            )

        self.assertEqual([asset], result)

    async def test_settings_include_multimodal_cost_controls(self) -> None:
        public = await get_public_settings(SettingsSession())

        self.assertEqual("fast", public["parser_profile"])
        self.assertEqual("dev", public["vision_provider"])
        self.assertEqual("dev", public["ocr_provider"])
        self.assertFalse(public["enable_vision_fallback"])
        self.assertEqual(4, public["max_vision_calls_per_document"])
        self.assertEqual(6, public["max_generation_context_chunks"])
        self.assertEqual(0.0, public["max_daily_model_cost"])

    def test_settings_update_accepts_multimodal_cost_controls(self) -> None:
        payload = SettingsUpdate(
            parser_profile="balanced",
            vision_provider="dev",
            ocr_provider="dev",
            enable_vision_fallback=True,
            max_vision_calls_per_document=2,
            max_generation_context_chunks=5,
            max_daily_model_cost=10.5,
        )

        self.assertEqual("balanced", payload.parser_profile)
        self.assertTrue(payload.enable_vision_fallback)

    def test_dev_vision_and_ocr_providers_are_registered(self) -> None:
        self.assertIsInstance(get_vision_provider({"vision_provider": "dev"}), DevVision)
        self.assertIsInstance(get_ocr_provider({"ocr_provider": "dev"}), DevOcr)

    def test_unknown_vision_and_ocr_providers_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsupported vision provider: unknown"):
            get_vision_provider({"vision_provider": "unknown"})
        with self.assertRaisesRegex(ValueError, "Unsupported OCR provider: unknown"):
            get_ocr_provider({"ocr_provider": "unknown"})

    def test_chunk_asset_id_has_document_asset_foreign_key(self) -> None:
        foreign_keys = Chunk.__table__.c.asset_id.foreign_keys

        self.assertTrue(foreign_keys)
        self.assertIn(
            "document_assets.id",
            {f"{fk.column.table.name}.{fk.column.name}" for fk in foreign_keys},
        )


if __name__ == "__main__":
    unittest.main()
