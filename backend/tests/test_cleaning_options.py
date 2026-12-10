"""I-03: cleaning rules are per version, previewable and re-runnable.

The repeated page-edge rule can be switched off or told to keep specific
blocks; the decision is previewed from the stored file without persisting
anything; a re-parse with new rules mints a new candidate whose parse identity
(and therefore chunk reuse and approval binding) changes with the rules.
"""
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.api.v1.documents import cleaning_preview, parse_preview, reparse
from app.ingestion.base import Block, ParsedDocument
from app.ingestion.cleaning import (
    CLEANING_POLICY_VERSION,
    CleaningOptions,
    block_hash,
    clean_parsed_document,
    preview_cleaning,
)
from app.ingestion.pipeline import _pipeline_fingerprints
from app.ingestion.processing_options import (
    InvalidProcessingOptions,
    cleaning_fingerprint,
    resolve_cleaning,
    summarize_processing_options,
    validate_cleaning,
)
from app.models.audit import AuditLog
from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.schemas.document import CleaningPreviewRequest, ReparseRequest
from app.services.document_service import create_document_with_upload, reparse_document

HEADER = "内部资料 请勿外传"


def _paged_document() -> ParsedDocument:
    return ParsedDocument(
        blocks=[
            Block(text=HEADER, page=1),
            Block(text="第一页正文，联系电话 13800138000。", page=1),
            Block(text="| 项目 | 金额 |\n| --- | --- |\n| 差旅 | 300 |", page=1, block_type="table"),
            Block(text=HEADER, page=2),
            Block(text="第二页正文。", page=2),
            Block(text="| 项目 | 金额 |\n| --- | --- |\n| 差旅 | 300 |", page=2, block_type="table"),
        ],
        page_count=2,
        parser_name="native_pdf",
    )


class CleaningOptionsTest(unittest.TestCase):
    def test_default_rule_removes_repeated_edges_but_never_tables(self):
        parsed = _paged_document()

        report = clean_parsed_document(parsed)

        self.assertEqual(2, report.removed_repeated_blocks)
        self.assertEqual((1, 2), report.removed_pages)
        self.assertEqual([0, 3], [block.block_index for block in report.removed_blocks])
        self.assertEqual(4, len(parsed.blocks))
        self.assertEqual(2, sum(1 for block in parsed.blocks if block.block_type == "table"))
        metadata = report.as_metadata()
        self.assertEqual(CLEANING_POLICY_VERSION, metadata["policy_version"])
        self.assertEqual({"remove_repeated_edges": True, "keep_hashes": []}, metadata["options"])
        # Locations only: the header text never enters the persisted report.
        self.assertNotIn("内部资料", str(metadata))
        self.assertEqual(
            {"hash", "page", "block_index", "heading_path", "chars"},
            set(metadata["removed_blocks"][0]),
        )

    def test_keep_hash_protects_the_block_and_is_reported(self):
        parsed = _paged_document()
        keep = block_hash(HEADER)

        report = clean_parsed_document(parsed, CleaningOptions(keep_hashes=frozenset({keep})))

        self.assertEqual(0, report.removed_repeated_blocks)
        self.assertEqual((keep,), report.kept_by_owner)
        self.assertEqual(6, len(parsed.blocks))

    def test_rule_switched_off_keeps_everything_and_still_hashes_text(self):
        parsed = _paged_document()

        report = clean_parsed_document(parsed, CleaningOptions(remove_repeated_edges=False))

        self.assertEqual(0, report.removed_repeated_blocks)
        self.assertEqual(6, len(parsed.blocks))
        self.assertEqual(64, len(report.normalized_text_hash))
        self.assertGreater(report.repeated_block_ratio, 0.0)

    def test_exempted_edge_blocks_do_not_count_as_duplicate_content(self):
        # Ten pages with a header and a footer: the default rule removes them;
        # keeping them (or switching the rule off) must not turn the version
        # into "duplicate content" for the quality gate.
        def document():
            blocks = []
            for page in range(1, 11):
                blocks.append(Block(text="XX 公司内部资料 请勿外传", page=page))
                blocks.append(Block(text=f"第{page}页正文，描述采购流程的第 {page} 个步骤。", page=page))
                blocks.append(Block(text="版本 V2.0 机密文件 未经许可不得复制", page=page))
            return ParsedDocument(blocks=blocks, page_count=10, parser_name="native_pdf")

        default = clean_parsed_document(document())
        self.assertEqual(20, default.removed_repeated_blocks)
        self.assertEqual(0.0, default.repeated_block_ratio)

        keep = frozenset({block_hash("XX 公司内部资料 请勿外传"), block_hash("版本 V2.0 机密文件 未经许可不得复制")})
        kept = clean_parsed_document(document(), CleaningOptions(keep_hashes=keep))
        self.assertEqual(0, kept.removed_repeated_blocks)
        self.assertEqual(0.0, kept.repeated_block_ratio)

        off = clean_parsed_document(document(), CleaningOptions(remove_repeated_edges=False))
        self.assertEqual(0.0, off.repeated_block_ratio)
        # Genuinely duplicated body text is still measured.
        duplicated = document()
        duplicated.blocks[1].text = duplicated.blocks[4].text
        self.assertGreater(clean_parsed_document(duplicated, CleaningOptions(remove_repeated_edges=False)).repeated_block_ratio, 0.0)

    def test_preview_does_not_mutate_and_carries_text_for_the_owner(self):
        parsed = _paged_document()

        preview = preview_cleaning(parsed)

        self.assertEqual(6, len(parsed.blocks))
        self.assertEqual([HEADER, HEADER], [block.text for block in preview.removed_blocks])
        applied = clean_parsed_document(_paged_document())
        self.assertEqual(applied.normalized_text_hash, preview.normalized_text_hash)

    def test_validation_and_fingerprint(self):
        self.assertIsNone(validate_cleaning(None, None))
        keep = block_hash(HEADER)
        self.assertEqual(
            {"remove_repeated_edges": True, "keep_hashes": [keep]},
            validate_cleaning(None, [keep.upper(), keep]),
        )
        with self.assertRaisesRegex(InvalidProcessingOptions, "invalid_keep_hash"):
            validate_cleaning(True, ["not-a-hash"])
        with self.assertRaisesRegex(InvalidProcessingOptions, "too_many_keep_hashes"):
            validate_cleaning(True, [f"{index:064x}" for index in range(201)])
        self.assertEqual(CleaningOptions(), resolve_cleaning({"cleaning": {"keep_hashes": ["bad"]}}))
        self.assertIsNone(cleaning_fingerprint({"cleaning": {"remove_repeated_edges": True}}))
        self.assertIsNotNone(cleaning_fingerprint({"cleaning": {"remove_repeated_edges": False}}))
        self.assertNotEqual(
            cleaning_fingerprint({"cleaning": {"remove_repeated_edges": False}}),
            cleaning_fingerprint({"cleaning": {"keep_hashes": [keep]}}),
        )
        self.assertEqual(
            {"cleaning": {"remove_repeated_edges": False, "keep_count": 1}, "correction_count": 0},
            summarize_processing_options({"cleaning": {"remove_repeated_edges": False, "keep_hashes": [keep]}}),
        )

    def test_parser_fingerprint_changes_only_for_non_default_cleaning(self):
        parsed = ParsedDocument(blocks=[Block(text="正文")], parser_name="native_pdf")

        def fingerprint(options):
            version = DocumentVersion(id=uuid.uuid4(), file_hash="h", processing_options=options)
            return _pipeline_fingerprints(
                version=version, parsed=parsed, filename="a.pdf", parser_profile="fast",
                runtime_settings={"enable_llm_contextualizer": False},
            )[1]

        self.assertEqual(fingerprint({}), fingerprint({"cleaning": {"remove_repeated_edges": True}}))
        self.assertNotEqual(fingerprint({}), fingerprint({"cleaning": {"remove_repeated_edges": False}}))


class _ReparseSession:
    def __init__(self, document, current, newest=None):
        self.document = document
        self.current = current
        self.newest = newest
        self.added = []

    async def get(self, model, object_id, **kwargs):
        if model is Document and object_id == self.document.id:
            return self.document
        if model is DocumentVersion and object_id == self.current.id:
            return self.current
        return None

    async def scalars(self, statement):
        return []

    async def scalar(self, statement):
        # The only scalar query is "newest version of the document".
        return self.newest or self.current

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        return None

    async def refresh(self, item):
        return None

    async def rollback(self):
        return None


class ReparseCleaningTest(unittest.IsolatedAsyncioTestCase):
    async def test_reparse_stores_cleaning_rules_and_audits_them(self):
        keep = block_hash(HEADER)
        current = DocumentVersion(
            id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=1, file_path="/tmp/a.pdf",
            file_hash="h", is_current=True, scan_status="clean",
            processing_options={"chunking": {"max_tokens": 300, "overlap_tokens": 40}},
        )
        document = Document(
            id=current.document_id, knowledge_base_id=uuid.uuid4(), filename="a.pdf",
            current_version_id=current.id, status="indexed",
        )
        db = _ReparseSession(document, current)
        with patch("app.services.document_service.enqueue_reparse", new=AsyncMock()):
            job = await reparse_document(
                db, document, parser_profile="fast", actor_id=uuid.uuid4(),
                remove_repeated_edges=False, keep_hashes=[keep],
            )
        created = next(item for item in db.added if isinstance(item, DocumentVersion))
        self.assertEqual(created.id, job.document_version_id)
        self.assertEqual(
            {"remove_repeated_edges": False, "keep_hashes": [keep]}, created.processing_options["cleaning"]
        )
        # Chunking is inherited alongside: cleaning rules do not reset it.
        self.assertEqual({"max_tokens": 300, "overlap_tokens": 40}, created.processing_options["chunking"])
        audit = next(item for item in db.added if isinstance(item, AuditLog))
        self.assertEqual("document.reparse", audit.action)
        self.assertEqual({"remove_repeated_edges": False, "keep_hashes": [keep]}, audit.details["cleaning"])

    async def test_reparse_merges_partial_cleaning_updates_with_existing_rules(self):
        keep = block_hash(HEADER)
        current = DocumentVersion(
            id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=1, file_path="/tmp/a.pdf",
            file_hash="h", is_current=True, scan_status="clean",
            processing_options={"cleaning": {"remove_repeated_edges": True, "keep_hashes": [keep]}},
        )
        document = Document(
            id=current.document_id, knowledge_base_id=uuid.uuid4(), filename="a.pdf",
            current_version_id=current.id, status="indexed",
        )
        db = _ReparseSession(document, current)
        with patch("app.services.document_service.enqueue_reparse", new=AsyncMock()):
            await reparse_document(
                db, document, parser_profile="fast", actor_id=uuid.uuid4(), remove_repeated_edges=False,
            )
        created = next(item for item in db.added if isinstance(item, DocumentVersion))
        # Switching the rule off keeps the blocks the owner had listed.
        self.assertEqual({"remove_repeated_edges": False, "keep_hashes": [keep]}, created.processing_options["cleaning"])

    async def test_reparse_rejects_malformed_keep_hashes(self):
        current = DocumentVersion(
            id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=1, file_path="/tmp/a.pdf",
            file_hash="h", is_current=True, scan_status="clean",
        )
        document = Document(
            id=current.document_id, knowledge_base_id=uuid.uuid4(), filename="a.pdf",
            current_version_id=current.id, status="indexed",
        )
        with self.assertRaisesRegex(InvalidProcessingOptions, "invalid_keep_hash"):
            await reparse_document(
                _ReparseSession(document, current), document, parser_profile="fast",
                actor_id=uuid.uuid4(), keep_hashes=["zzz"],
            )

    async def test_reparse_endpoint_passes_cleaning_and_maps_errors(self):
        document = Document(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="a.pdf")
        db = AsyncMock()
        db.get = AsyncMock(return_value=document)
        service = AsyncMock(side_effect=InvalidProcessingOptions("invalid_keep_hash"))
        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            patch("app.api.v1.documents._ensure_can_start_job", new=AsyncMock()),
            patch("app.api.v1.documents.document_service.reparse_document", new=service),
            self.assertRaises(HTTPException) as raised,
        ):
            await reparse(
                document.id,
                ReparseRequest(parser_profile="fast", remove_repeated_edges=False, keep_hashes=["zzz"]),
                user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                db=db,
            )
        self.assertEqual(400, raised.exception.status_code)
        self.assertEqual("invalid_keep_hash", raised.exception.detail["code"])
        self.assertEqual(False, service.await_args.kwargs["remove_repeated_edges"])
        self.assertEqual(["zzz"], service.await_args.kwargs["keep_hashes"])

    async def test_same_name_reupload_inherits_cleaning_rules(self):
        kb_id = uuid.uuid4()
        current = DocumentVersion(
            id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=1, file_path="/tmp/a.md",
            file_hash="old", processing_options={
                "cleaning": {"remove_repeated_edges": False, "keep_hashes": []},
                "corrections": [{"content_hash": "x", "content": "y"}],
            },
        )
        document = Document(
            id=current.document_id, knowledge_base_id=kb_id, filename="a.md",
            current_version_id=current.id, status="indexed",
        )

        class UploadSession:
            def __init__(self):
                self.added = []
                self.calls = 0

            async def scalar(self, statement):
                self.calls += 1
                # 1st: exact-file duplicate lookup, 2nd: existing document by name.
                return None if self.calls == 1 else document

            async def scalars(self, statement):
                return [current]

            def add(self, item):
                self.added.append(item)

            async def flush(self):
                return None

            async def commit(self):
                return None

            async def refresh(self, item):
                return None

            async def rollback(self):
                return None

        with tempfile.TemporaryDirectory() as tmp_dir:
            db = UploadSession()
            with patch("app.services.document_service.settings") as patched:
                patched.upload_dir = tmp_dir
                patched.parser_profile = "auto"
                await create_document_with_upload(
                    db, kb_id, "a.md", "text/markdown", b"new bytes", enqueue_job=False
                )
        version = next(item for item in db.added if isinstance(item, DocumentVersion))
        # Cleaning rules describe how the document is processed and follow it;
        # corrections target the old file's text and do not.
        self.assertEqual(
            {"cleaning": {"remove_repeated_edges": False, "keep_hashes": []}}, version.processing_options
        )


class _PreviewSession:
    """The preview resolves the document, then the versions a re-parse would
    use: the served version's file and the newest version's options."""

    def __init__(self, version, document, *, newest=None):
        self.get = AsyncMock(return_value=document)
        self.sources = AsyncMock(return_value=(version, newest or version))
        self.added = []
        self.commits = 0

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1


def _preview_call(version, document, request, *, newest=None, parse=None):
    db = _PreviewSession(version, document, newest=newest)
    return (
        patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
        patch("app.api.v1.documents.document_service.resolve_reparse_sources", new=db.sources),
        patch("app.api.v1.documents.load_and_parse", side_effect=parse or (lambda *a, **k: _paged_document())),
        db,
    )


class CleaningPreviewEndpointTest(unittest.IsolatedAsyncioTestCase):
    def _fixture(self, tmp: str, options=None):
        path = Path(tmp) / "v1.pdf"
        path.write_bytes(b"%PDF-stub")
        document = Document(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="制度.pdf",
            mime_type="application/pdf", status="indexed",
        )
        version = DocumentVersion(
            id=uuid.uuid4(), document_id=document.id, version_no=1, file_path=str(path),
            parser_name="mineru_pipeline", processing_options=options or {}, scan_status="clean",
        )
        return document, version

    async def test_first_unpublished_upload_requires_clean_scan_before_reading_or_parsing(self):
        for scan_status in ("pending", "infected", "failed", None):
            with self.subTest(scan_status=scan_status), tempfile.TemporaryDirectory() as tmp:
                document, version = self._fixture(tmp)
                document.current_version_id = None
                version.is_current = False
                version.scan_status = scan_status
                db = _PreviewSession(version, document)
                # Exercise the actual resolver's fallback to the first upload.
                db.scalar = AsyncMock(side_effect=[None, version, version])
                with (
                    patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
                    patch.object(Path, "read_bytes") as read,
                    patch("app.api.v1.documents.load_and_parse") as parse,
                    self.assertRaises(HTTPException) as raised,
                ):
                    await cleaning_preview(
                        document.id, CleaningPreviewRequest(),
                        user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
                    )
                self.assertEqual(409, raised.exception.status_code)
                self.assertEqual("original_not_scan_clean", raised.exception.detail["code"])
                read.assert_not_called()
                parse.assert_not_called()
                self.assertEqual(0, db.commits)

    async def test_owner_preview_compares_current_and_requested_rules_with_redacted_snippets(self):
        with tempfile.TemporaryDirectory() as tmp:
            document, version = self._fixture(tmp)
            db = _PreviewSession(version, document)
            keep = block_hash(HEADER)
            permission = AsyncMock()
            with (
                patch("app.api.v1.documents.require_kb_permission", new=permission),
                patch("app.api.v1.documents.document_service.resolve_reparse_sources", new=db.sources),
                patch("app.api.v1.documents.load_and_parse", side_effect=lambda *a, **k: _paged_document()),
            ):
                result = await cleaning_preview(
                    document.id,
                    CleaningPreviewRequest(keep_hashes=[keep]),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                    db=db,
                )
        self.assertEqual(("owner",), permission.await_args.kwargs["levels"])
        self.assertEqual((version.id, version.id), (result.version_id, result.options_version_id))
        self.assertEqual(2, result.removed_now)
        self.assertEqual(0, result.removed_after)
        self.assertTrue(result.changed)
        self.assertTrue(result.parser_mismatch)
        self.assertEqual("native_pdf", result.parser_name)
        self.assertEqual({"remove_repeated_edges": True, "keep_hashes": [keep]}, result.requested_options)
        self.assertEqual([(1, 0), (2, 3)], [(block.page, block.block_index) for block in result.blocks])
        self.assertTrue(all(block.removed_now and not block.removed_after and block.kept_by_owner for block in result.blocks))
        self.assertEqual(HEADER, result.blocks[0].snippet)
        audit = next(item for item in db.added if isinstance(item, AuditLog))
        self.assertEqual("document.cleaning_preview", audit.action)
        self.assertEqual(1, db.commits)

    async def test_preview_snippets_are_redacted(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="值班电话 13800138000", page=1),
                Block(text="正文一", page=1),
                Block(text="值班电话 13800138000", page=2),
                Block(text="正文二", page=2),
            ],
            page_count=2,
            parser_name="native_pdf",
        )
        with tempfile.TemporaryDirectory() as tmp:
            document, version = self._fixture(tmp)
            permission, sources, parser, db = _preview_call(
                version, document, None, parse=lambda *a, **k: parsed
            )
            with permission, sources, parser:
                result = await cleaning_preview(
                    document.id, CleaningPreviewRequest(),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
                )
        self.assertEqual(2, result.removed_now)
        self.assertNotIn("13800138000", result.blocks[0].snippet)
        self.assertFalse(result.changed)

    async def test_preview_merges_omitted_fields_with_the_current_rules_and_lists_kept_blocks(self):
        # A version that keeps the header: toggling nothing (the first click of
        # "预览清洗影响" sends only remove_repeated_edges) must predict "no
        # change", and the kept block must be listed so the keep can be revoked.
        keep = block_hash(HEADER)
        with tempfile.TemporaryDirectory() as tmp:
            # The served version (file) and a newer pending candidate that
            # already keeps the header (rules): the preview must combine them
            # exactly like a re-parse would.
            document, version = self._fixture(tmp)
            version.parser_profile = "balanced"
            version.parser_name = "native_pdf"
            newest = DocumentVersion(
                id=uuid.uuid4(), document_id=document.id, version_no=2, file_path=version.file_path,
                parser_name="native_pdf", parser_profile="balanced",
                scan_status="pending",
                processing_options={"cleaning": {"remove_repeated_edges": True, "keep_hashes": [keep]}},
            )
            calls = []

            def fake_parse(*args, **kwargs):
                calls.append(kwargs.get("parser_profile"))
                return _paged_document()

            permission, sources, parser, db = _preview_call(
                version, document, None, newest=newest, parse=fake_parse
            )
            with permission, sources, parser:
                unchanged = await cleaning_preview(
                    document.id, CleaningPreviewRequest(remove_repeated_edges=True),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
                )
                revoked = await cleaning_preview(
                    document.id, CleaningPreviewRequest(keep_hashes=[]),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
                )
        self.assertEqual(["balanced", "balanced"], calls)
        self.assertEqual((version.id, newest.id), (unchanged.version_id, unchanged.options_version_id))
        self.assertEqual("balanced", unchanged.parser_profile)
        self.assertFalse(unchanged.parser_mismatch)
        self.assertEqual({"remove_repeated_edges": True, "keep_hashes": [keep]}, unchanged.requested_options)
        self.assertEqual((0, 0, False), (unchanged.removed_now, unchanged.removed_after, unchanged.changed))
        self.assertEqual([(1, 0), (2, 3)], [(block.page, block.block_index) for block in unchanged.blocks])
        self.assertTrue(all(block.kept_by_owner and not block.removed_now and not block.removed_after for block in unchanged.blocks))
        self.assertEqual({"remove_repeated_edges": True, "keep_hashes": []}, revoked.requested_options)
        self.assertEqual((0, 2, True), (revoked.removed_now, revoked.removed_after, revoked.changed))
        self.assertTrue(all(block.removed_after and not block.kept_by_owner for block in revoked.blocks))

    async def test_preview_profile_follows_the_version_or_the_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            document, version = self._fixture(tmp)
            version.parser_profile = "auto"
            version.parser_name = "native_pdf"
            calls = []

            def fake_parse(*args, **kwargs):
                calls.append(kwargs.get("parser_profile"))
                return _paged_document()

            permission, sources, parser, db = _preview_call(version, document, None, parse=fake_parse)
            with permission, sources, parser:
                auto = await cleaning_preview(
                    document.id, CleaningPreviewRequest(),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
                )
                requested = await cleaning_preview(
                    document.id, CleaningPreviewRequest(parser_profile="high_accuracy"),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
                )
        # An auto-routed version cannot be previewed with "auto": fall back to
        # fast and say so; a requested native profile is used as given.
        self.assertEqual(["fast", "high_accuracy"], calls)
        self.assertTrue(auto.parser_mismatch)
        self.assertTrue(requested.parser_mismatch)
        self.assertEqual("high_accuracy", requested.parser_profile)

    async def test_preview_maps_parser_failures_to_409(self):
        with tempfile.TemporaryDirectory() as tmp:
            document, version = self._fixture(tmp)
            db = _PreviewSession(version, document)
            with (
                patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
                patch("app.api.v1.documents.document_service.resolve_reparse_sources", new=db.sources),
                patch("app.api.v1.documents.load_and_parse", side_effect=RuntimeError("damaged pdf")),
                self.assertRaises(HTTPException) as raised,
            ):
                await cleaning_preview(
                    document.id, CleaningPreviewRequest(),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
                )
        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual("cleaning_preview_failed", raised.exception.detail["code"])

    async def test_preview_redacts_before_truncating_snippets(self):
        # Redaction must see the whole block: a number straddling the snippet
        # boundary would otherwise survive as a partial digit run.
        padding = "值" * 140
        header = f"{padding} 13800138000"
        parsed = ParsedDocument(
            blocks=[
                Block(text=header, page=1),
                Block(text="正文一", page=1),
                Block(text=header, page=2),
                Block(text="正文二", page=2),
            ],
            page_count=2,
            parser_name="native_pdf",
        )
        with tempfile.TemporaryDirectory() as tmp:
            document, version = self._fixture(tmp)
            permission, sources, parser, db = _preview_call(
                version, document, None, parse=lambda *a, **k: parsed
            )
            with permission, sources, parser, patch("app.api.v1.documents.CLEANING_PREVIEW_SNIPPET_CHARS", 145):
                result = await cleaning_preview(
                    document.id, CleaningPreviewRequest(),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
                )
        self.assertEqual(2, result.removed_now)
        self.assertNotIn("1380", result.blocks[0].snippet)
        self.assertIn("[", result.blocks[0].snippet)
        self.assertLessEqual(len(result.blocks[0].snippet), 145)

    async def test_preview_rejects_bad_hashes_and_missing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            document, version = self._fixture(tmp)
            db = _PreviewSession(version, document)
            with (
                patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
                patch("app.api.v1.documents.document_service.resolve_reparse_sources", new=db.sources),
                self.assertRaises(HTTPException) as raised,
            ):
                await cleaning_preview(
                    document.id, CleaningPreviewRequest(keep_hashes=["nope"]),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
                )
            self.assertEqual(400, raised.exception.status_code)
            version.file_path = str(Path(tmp) / "missing.pdf")
            with (
                patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
                patch("app.api.v1.documents.document_service.resolve_reparse_sources", new=db.sources),
                self.assertRaises(HTTPException) as raised,
            ):
                await cleaning_preview(
                    document.id, CleaningPreviewRequest(),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
                )
            self.assertEqual(409, raised.exception.status_code)
            self.assertEqual("version_file_unavailable", raised.exception.detail["code"])


class PreviewMetadataTest(unittest.IsolatedAsyncioTestCase):
    async def test_parse_preview_exposes_cleaning_locations_and_structure_findings(self):
        now = datetime.now(timezone.utc)
        document = Document(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="制度.pdf",
            mime_type="application/pdf", status="indexed", current_version_id=uuid.uuid4(),
            created_at=now, updated_at=now,
        )
        version = DocumentVersion(
            id=document.current_version_id, document_id=document.id, version_no=1,
            file_path="制度.pdf", is_current=True, index_status="indexed", publish_status="published",
            created_at=now, updated_at=now,
            parse_metadata={
                "cleaning": {
                    "policy_version": CLEANING_POLICY_VERSION,
                    "removed_repeated_blocks": 1,
                    "removed_hashes": ["a" * 64],
                    "removed_pages": [1],
                    "protected_pages": [],
                    "removed_blocks": [{"hash": "a" * 64, "page": 1, "block_index": 0, "heading_path": "", "chars": 9}],
                    "kept_by_owner": [],
                    "options": {"remove_repeated_edges": True, "keep_hashes": []},
                    "normalized_text_hash": "b" * 64,
                },
                "quality_report": {
                    "status": "degraded",
                    "structure": {
                        "counts": {"table_ragged_rows": 1, "empty_page": 1},
                        "findings": [
                            {"code": "table_ragged_rows", "page": 2, "char_start": 0, "char_end": 4},
                            {"code": "empty_page", "page": 3, "char_start": -1, "char_end": -1},
                            {"code": "list_numbering_gap", "page": 2, "char_start": 12, "char_end": 14},
                        ],
                    },
                },
            },
        )
        chunks = [
            Chunk(
                id=uuid.uuid4(), document_id=document.id, document_version_id=version.id,
                knowledge_base_id=document.knowledge_base_id, seq=index, content="正文", content_hash="h",
                char_start=index * 5, char_end=index * 5 + 5, created_at=now, updated_at=now,
            )
            for index in range(3)
        ]
        db = AsyncMock()
        db.get = AsyncMock(side_effect=[document, version])
        db.scalars = AsyncMock(side_effect=[chunks, []])
        with patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()):
            result = await parse_preview(
                document.id, offset=0, limit=50, user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
            )
        self.assertEqual(1, result.cleaning["removed_repeated_blocks"])
        self.assertEqual([{"hash": "a" * 64, "page": 1, "block_index": 0, "heading_path": "", "chars": 9}], result.cleaning["removed_blocks"])
        # The document-wide normalized hash is not part of the preview payload.
        self.assertNotIn("normalized_text_hash", result.cleaning)
        self.assertEqual({"table_ragged_rows": 1, "empty_page": 1}, result.structure["counts"])
        # Offset 0 is the first block and must map to chunk 0 ([0, 5)); a
        # page-only finding has no chunk; offset 12 lies in chunk 2 ([10, 15)).
        self.assertEqual((2, 0), (result.structure["findings"][0]["page"], result.structure["findings"][0]["chunk_seq"]))
        self.assertIsNone(result.structure["findings"][1]["chunk_seq"])
        self.assertEqual(2, result.structure["findings"][2]["chunk_seq"])


if __name__ == "__main__":
    unittest.main()
