"""I-04/I-05: paged proofreading, owner corrections and document-level chunking.

Corrections ride on a derived version and are applied by the ingestion
pipeline, so the text that gets indexed is exactly the text the owner
proofread; a chunking change always mints a new candidate.
"""
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from app.api.v1.documents import correct_document, parse_preview, reparse
from app.config import settings
from app.ingestion.base import Block, ChunkDraft, ParsedDocument
from app.ingestion.chunker import chunk_document
from app.ingestion.pipeline import (
    _candidate_fingerprint,
    _fingerprint,
    _load_approved_candidate,
    _pipeline_fingerprints,
    _reuse_source_version_id,
    run_ingestion,
)
from app.ingestion.redaction import POLICY_VERSION as REDACTION_POLICY_VERSION
from app.ingestion.tokenizer import estimate_tokens
from app.ingestion.processing_options import (
    ChunkingOptions,
    InvalidProcessingOptions,
    apply_corrections,
    content_hash,
    corrections_fingerprint,
    merge_corrections,
    resolve_chunking,
    resolve_corrections,
    validate_chunking,
)
from app.models.audit import AuditLog
from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.schemas.document import (
    DocumentCorrectionItem,
    DocumentCorrectionRequest,
    ReparseRequest,
)
from app.services.document_service import (
    InvalidDocumentCorrection,
    correct_document_version,
    create_document_with_upload,
    reparse_document,
)


def _draft(seq: int, content: str) -> ChunkDraft:
    return ChunkDraft(
        seq=seq, content=content, heading_path="报销", page_from=1, page_to=1,
        char_start=seq * 100, char_end=seq * 100 + len(content), token_count=len(content),
    )


class ProcessingOptionsTest(unittest.TestCase):
    def test_chunking_validation_bounds_and_defaults(self):
        self.assertIsNone(validate_chunking(None, None))
        self.assertEqual(
            {"max_tokens": 300, "overlap_tokens": settings.chunk_overlap_tokens},
            validate_chunking(300, None),
        )
        with self.assertRaisesRegex(InvalidProcessingOptions, "chunk_max_tokens_out_of_range"):
            validate_chunking(10, None)
        with self.assertRaisesRegex(InvalidProcessingOptions, "chunk_overlap_tokens_out_of_range"):
            validate_chunking(200, 150)
        self.assertEqual(
            ChunkingOptions(settings.chunk_max_tokens, settings.chunk_overlap_tokens),
            resolve_chunking({"chunking": {"max_tokens": "bad"}}),
        )
        self.assertEqual(
            ChunkingOptions(256, 32), resolve_chunking({"chunking": {"max_tokens": 256, "overlap_tokens": 32}})
        )

    def test_corrections_apply_by_original_hash_and_follow_chains(self):
        first = _draft(0, "报销上限为 200 元。")
        second = _draft(1, "需在 7 天内提交。")
        untouched = _draft(2, "其他条款。")
        corrections = resolve_corrections(
            {
                "corrections": [
                    {"content_hash": content_hash(first.content), "content": "报销上限为 2000 元。"},
                    # The owner corrected the corrected text again on the next version.
                    {"content_hash": content_hash("报销上限为 2000 元。"), "content": "报销上限为 2,000 元。"},
                    {"content_hash": content_hash(second.content), "content": "需在 15 天内提交。"},
                    {"content_hash": "missing", "content": "从未出现的片段"},
                ]
            }
        )

        report = apply_corrections([first, second, untouched], corrections)

        self.assertEqual("报销上限为 2,000 元。", first.content)
        self.assertEqual("需在 15 天内提交。", second.content)
        self.assertEqual("其他条款。", untouched.content)
        self.assertTrue(first.metadata["correction"]["applied"])
        self.assertNotIn("correction", untouched.metadata)
        self.assertEqual(3, report.applied)
        self.assertEqual(1, report.unapplied)
        self.assertEqual(estimate_tokens(first.content), first.token_count)

    def test_merge_replaces_same_target_and_fingerprint_tracks_content(self):
        target = content_hash("原文")
        merged = merge_corrections(
            {"corrections": [{"content_hash": target, "content": "旧修正", "seq": 3}]},
            [{"content_hash": target, "content": "新修正", "seq": 3}],
        )
        self.assertEqual([{"content_hash": target, "content": "新修正", "seq": 3}], merged)
        self.assertIsNone(corrections_fingerprint({}))
        self.assertNotEqual(
            corrections_fingerprint({"corrections": [{"content_hash": target, "content": "A"}]}),
            corrections_fingerprint({"corrections": [{"content_hash": target, "content": "B"}]}),
        )
        with self.assertRaisesRegex(InvalidProcessingOptions, "too_many_corrections"):
            merge_corrections(
                {},
                [{"content_hash": str(index), "content": "x"} for index in range(501)],
            )

    def test_candidate_fingerprint_binds_approval_to_corrections(self):
        version = DocumentVersion(
            id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=1, file_hash="abc",
            processing_options={},
        )
        base = _candidate_fingerprint(
            version, parser_profile="fast", parser_name="native", normalized_text_hash="h", quality_policy="q"
        )
        # Candidates persisted before corrections existed keep their recorded
        # fingerprint, so approving them after the upgrade does not go stale.
        legacy = _fingerprint(
            {
                "file_hash": "abc",
                "parser_profile": "fast",
                "parser_name": "native",
                "normalized_text_hash": "h",
                "quality_policy": "q",
                "redaction_policy": REDACTION_POLICY_VERSION,
            }
        )
        self.assertEqual(legacy, base)
        version.processing_options = {
            "corrections": [{"content_hash": content_hash("原文"), "content": "修正"}]
        }
        corrected = _candidate_fingerprint(
            version, parser_profile="fast", parser_name="native", normalized_text_hash="h", quality_policy="q"
        )
        self.assertNotEqual(base, corrected)

    def test_parser_fingerprint_changes_with_document_chunking(self):
        version = SimpleNamespace(file_hash="abc")
        runtime = {"embedding_provider": "dev", "embedding_model": "m", "embedding_dim": 8, "embedding_base_url": ""}
        default = _pipeline_fingerprints(
            version=version, parsed=ParsedDocument(blocks=[]), filename="a.md",
            parser_profile="fast", runtime_settings=runtime,
        )
        explicit_default = _pipeline_fingerprints(
            version=version, parsed=ParsedDocument(blocks=[]), filename="a.md",
            parser_profile="fast", runtime_settings=runtime,
            chunking=ChunkingOptions(settings.chunk_max_tokens, settings.chunk_overlap_tokens),
        )
        custom = _pipeline_fingerprints(
            version=version, parsed=ParsedDocument(blocks=[]), filename="a.md",
            parser_profile="fast", runtime_settings=runtime, chunking=ChunkingOptions(256, 32),
        )
        self.assertEqual(default[1], explicit_default[1])
        self.assertNotEqual(default[1], custom[1])

    def test_zero_overlap_never_repeats_the_previous_unit(self):
        parsed = ParsedDocument(
            blocks=[Block(text="第一句话很长很长很长。第二句话也很长很长很长。第三句话继续很长很长。", heading_path=["制度"])]
        )
        drafts = chunk_document(parsed, max_tokens=12, overlap_tokens=0)
        self.assertGreater(len(drafts), 1)
        for previous, following in zip(drafts, drafts[1:]):
            self.assertEqual(previous.char_end, following.char_start)

    def test_chunk_reuse_prefers_the_version_a_correction_derived_from(self):
        current_id = uuid.uuid4()
        source_id = uuid.uuid4()
        document = Document(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="a.md", current_version_id=current_id)
        derived = DocumentVersion(
            id=uuid.uuid4(), document_id=document.id, version_no=3,
            processing_options={"derived_from_version_id": str(source_id)},
        )
        plain = DocumentVersion(id=uuid.uuid4(), document_id=document.id, version_no=3, processing_options={})
        self.assertEqual(source_id, _reuse_source_version_id(document, derived))
        self.assertEqual(current_id, _reuse_source_version_id(document, plain))


class _CorrectionSession:
    def __init__(
        self,
        document: Document,
        version: DocumentVersion,
        chunks: list[Chunk],
        max_version_no: int,
        newest: DocumentVersion | None = None,
    ):
        self.document = document
        self.version = version
        self.chunks = chunks
        self.max_version_no = max_version_no
        self.newest = newest
        self.added = []
        self.commits = 0

    async def get(self, model, object_id, **kwargs):
        if model is Document and object_id == self.document.id:
            return self.document
        if model is DocumentVersion and object_id == self.version.id:
            return self.version
        return None

    async def scalars(self, statement):
        return list(self.chunks)

    async def scalar(self, statement):
        # The only scalar query is "newest version of the document".
        if self.newest is not None:
            return self.newest
        return SimpleNamespace(version_no=self.max_version_no, processing_options={})

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1

    async def refresh(self, item):
        return None

    async def rollback(self):
        return None


class CorrectionServiceTest(unittest.IsolatedAsyncioTestCase):
    def _fixture(self, index_status="indexed"):
        document = Document(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="制度.pdf",
            current_version_id=None, status="review_required",
        )
        version = DocumentVersion(
            id=uuid.uuid4(), document_id=document.id, version_no=2, file_path="/tmp/v2.pdf",
            file_hash="hash", size_bytes=10, page_count=3, parser_profile="auto", parser_name="native_pdf",
            index_status=index_status, scan_status="clean", publish_status="pending",
            processing_options={"chunking": {"max_tokens": 256, "overlap_tokens": 32}},
        )
        chunks = [
            Chunk(
                id=uuid.uuid4(), document_id=document.id, document_version_id=version.id,
                knowledge_base_id=document.knowledge_base_id, seq=index,
                content=content, content_hash=content_hash(content),
            )
            for index, content in enumerate(["报销上限为 200 元。", "需在 7 天内提交。"])
        ]
        return document, version, chunks

    async def test_correction_mints_derived_version_with_redacted_text(self):
        document, version, chunks = self._fixture()
        db = _CorrectionSession(document, version, chunks, max_version_no=4)
        enqueue = AsyncMock()
        actor = uuid.uuid4()

        with patch("app.services.document_service.enqueue_reindex", new=enqueue):
            next_version, job, corrected = await correct_document_version(
                db, document, version,
                items=[
                    (chunks[0].id, "报销上限为 2000 元。联系 alice@example.com 确认。"),
                    (chunks[1].id, "需在 7 天内提交。"),
                ],
                reason="原文第 3 页写明 2000 元",
                actor_id=actor,
            )

        self.assertEqual(1, corrected)
        self.assertEqual(5, next_version.version_no)
        self.assertEqual(version.file_path, next_version.file_path)
        self.assertEqual("auto", next_version.parser_profile)
        self.assertFalse(next_version.is_current)
        options = next_version.processing_options
        self.assertEqual({"max_tokens": 256, "overlap_tokens": 32}, options["chunking"])
        self.assertEqual(str(version.id), options["derived_from_version_id"])
        self.assertEqual(1, len(options["corrections"]))
        correction = options["corrections"][0]
        self.assertEqual(chunks[0].content_hash, correction["content_hash"])
        self.assertNotIn("alice@example.com", correction["content"])
        self.assertIn("2000 元", correction["content"])
        self.assertEqual("reindex", job.type)
        self.assertEqual(next_version.id, job.document_version_id)
        enqueue.assert_awaited_once_with(str(job.id))
        audit = [item for item in db.added if isinstance(item, AuditLog)]
        self.assertEqual(["document.corrected"], [item.action for item in audit])
        self.assertEqual(1, audit[0].details["corrected_chunks"])
        self.assertEqual(str(version.id), audit[0].details["source_version_id"])

    async def test_correction_keeps_fixes_that_a_newer_version_already_carries(self):
        document, version, chunks = self._fixture()
        newer = DocumentVersion(
            id=uuid.uuid4(), document_id=document.id, version_no=4, file_path=version.file_path,
            processing_options={
                "chunking": {"max_tokens": 256, "overlap_tokens": 32},
                "corrections": [
                    {"content_hash": chunks[1].content_hash, "content": "需在 15 天内提交。", "seq": 1},
                ],
                "derived_from_version_id": str(version.id),
            },
        )
        db = _CorrectionSession(document, version, chunks, max_version_no=4, newest=newer)

        with patch("app.services.document_service.enqueue_reindex", new=AsyncMock()):
            next_version, _, corrected = await correct_document_version(
                db, document, version,
                items=[(chunks[0].id, "报销上限为 2000 元。")],
                reason="基于旧预览提交的第二处修正",
                actor_id=uuid.uuid4(),
            )

        # The fix submitted against the older preview is merged with the fix the
        # newer version already carries instead of silently dropping it.
        self.assertEqual(1, corrected)
        self.assertEqual(5, next_version.version_no)
        merged = {item["content_hash"]: item["content"] for item in next_version.processing_options["corrections"]}
        self.assertEqual(
            {chunks[0].content_hash: "报销上限为 2000 元。", chunks[1].content_hash: "需在 15 天内提交。"},
            merged,
        )
        self.assertEqual(str(version.id), next_version.processing_options["derived_from_version_id"])

    async def test_correction_rejects_foreign_chunks_and_noop_edits(self):
        document, version, chunks = self._fixture()
        db = _CorrectionSession(document, version, chunks, max_version_no=2)
        with self.assertRaisesRegex(InvalidDocumentCorrection, "chunk_not_in_version"):
            await correct_document_version(
                db, document, version, items=[(uuid.uuid4(), "别的文档")], reason="x", actor_id=uuid.uuid4()
            )
        with self.assertRaisesRegex(InvalidDocumentCorrection, "no_changes"):
            await correct_document_version(
                db, document, version, items=[(chunks[0].id, chunks[0].content)], reason="x", actor_id=uuid.uuid4()
            )
        stale = self._fixture(index_status="stale")
        with self.assertRaisesRegex(InvalidDocumentCorrection, "version_not_correctable"):
            await correct_document_version(
                _CorrectionSession(*stale, max_version_no=2), stale[0], stale[1],
                items=[(stale[2][0].id, "改动")], reason="x", actor_id=uuid.uuid4(),
            )
        self.assertEqual(0, db.commits)


class _ApiSession:
    def __init__(self, document, version):
        self.document = document
        self.version = version
        self.get = AsyncMock(side_effect=[document, version])


class CorrectionEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_endpoint_requires_owner_and_maps_service_errors(self):
        document = Document(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="a.md")
        version = DocumentVersion(id=uuid.uuid4(), document_id=document.id, version_no=1)
        db = _ApiSession(document, version)
        permission = AsyncMock()
        with (
            patch("app.api.v1.documents.require_kb_permission", new=permission),
            patch("app.api.v1.documents._ensure_can_start_job", new=AsyncMock()),
            patch(
                "app.api.v1.documents.document_service.correct_document_version",
                new=AsyncMock(side_effect=InvalidDocumentCorrection("no_changes")),
            ),
            self.assertRaises(HTTPException) as raised,
        ):
            await correct_document(
                document.id,
                DocumentCorrectionRequest(
                    version_id=version.id, reason="修正",
                    items=[DocumentCorrectionItem(chunk_id=uuid.uuid4(), content="新文本")],
                ),
                user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                db=db,
            )
        self.assertEqual(("owner",), permission.await_args.kwargs["levels"])
        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual("no_changes", raised.exception.detail["code"])

    async def test_endpoint_rejects_version_of_another_document(self):
        document = Document(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="a.md")
        foreign = DocumentVersion(id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=1)
        db = _ApiSession(document, foreign)
        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            self.assertRaises(HTTPException) as raised,
        ):
            await correct_document(
                document.id,
                DocumentCorrectionRequest(
                    version_id=foreign.id, reason="修正",
                    items=[DocumentCorrectionItem(chunk_id=uuid.uuid4(), content="新文本")],
                ),
                user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                db=db,
            )
        self.assertEqual(404, raised.exception.status_code)


class FakeIngestionSession:
    def __init__(self, version: DocumentVersion):
        self.version = version
        self.statements = []
        self.added = []

    async def get(self, model, object_id):
        if model is DocumentVersion and object_id == self.version.id:
            return self.version
        return None

    async def execute(self, statement):
        self.statements.append(statement)

    async def scalar(self, statement):
        return None

    async def flush(self):
        return None

    def add(self, item):
        self.added.append(item)


class FakeEmbedder:
    def __init__(self):
        self.texts = []

    async def embed(self, texts):
        self.texts.extend(texts)
        return [[0.1] * settings.embedding_dim for _ in texts]


class ApprovedCandidateIdentityTest(unittest.IsolatedAsyncioTestCase):
    async def test_quality_policy_upgrade_keeps_pending_candidates_approvable(self):
        # The approval binds to the reviewed content under the policy the
        # candidate was parsed with; a newer deployed policy must not turn the
        # owner's approval into a stale outcome.
        from sqlalchemy.ext.asyncio import AsyncSession

        version = DocumentVersion(
            id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=1, file_hash="abc",
            parser_profile="fast", parser_name="native_markdown", normalized_text_hash="h",
            processing_options={}, page_count=1, parse_warnings=[],
            parse_metadata={"policy_version": "quality-v2", "quality_report": {"policy_version": "quality-v2"}},
        )
        version.candidate_fingerprint = _candidate_fingerprint(
            version, parser_profile="fast", parser_name="native_markdown",
            normalized_text_hash="h", quality_policy="quality-v2",
        )
        chunk = Chunk(
            id=uuid.uuid4(), document_id=version.document_id, document_version_id=version.id,
            knowledge_base_id=uuid.uuid4(), seq=0, content="正文", heading_path="", page_from=1,
            page_to=1, char_start=0, char_end=2, token_count=1, block_type="text",
            block_metadata={"_pipeline": {"signature": "s", "candidate_fingerprint": version.candidate_fingerprint}},
        )
        db = AsyncMock(spec=AsyncSession)
        db.scalars = AsyncMock(return_value=[chunk])

        with patch("app.ingestion.pipeline.QUALITY_POLICY_VERSION", "quality-v3"):
            loaded = await _load_approved_candidate(db, version)

        self.assertIsNotNone(loaded)
        parsed, drafts = loaded
        self.assertEqual(["正文"], [draft.content for draft in drafts])
        # Content changes still rebind the approval.
        version.normalized_text_hash = "changed"
        with patch("app.ingestion.pipeline.QUALITY_POLICY_VERSION", "quality-v3"):
            self.assertIsNone(await _load_approved_candidate(db, version))


class CorrectionPipelineTest(unittest.IsolatedAsyncioTestCase):
    async def test_ingestion_indexes_corrected_text_and_uses_document_chunking(self):
        original = "员工应在行程结束后7天内提交报销申请。"
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.md"
            file_path.write_text("policy", encoding="utf-8")
            version_id = uuid.uuid4()
            document = Document(
                id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="policy.md",
                mime_type="text/markdown", current_version_id=version_id,
            )
            version = DocumentVersion(
                id=version_id, document_id=document.id, version_no=1, file_path=str(file_path),
                is_current=True,
                processing_options={
                    "chunking": {"max_tokens": 128, "overlap_tokens": 16},
                    "corrections": [
                        {"content_hash": content_hash(original), "content": "员工应在行程结束后15天内提交报销申请。"},
                        {"content_hash": "never-matches", "content": "多余修正"},
                    ],
                },
            )
            db = FakeIngestionSession(version)
            embedder = FakeEmbedder()
            chunker = Mock()

            def fake_chunk_document(parsed, *, max_tokens, overlap_tokens):
                chunker(max_tokens=max_tokens, overlap_tokens=overlap_tokens)
                return [_draft(0, original), _draft(1, "其他条款。")]

            with (
                patch(
                    "app.ingestion.pipeline.load_and_parse",
                    return_value=ParsedDocument(blocks=[Block(text=original, heading_path=["报销"], page=1)]),
                ),
                patch("app.ingestion.pipeline.chunk_document", side_effect=fake_chunk_document),
                patch("app.ingestion.pipeline.get_embedder", return_value=embedder),
            ):
                result = await run_ingestion(db, document)

        self.assertEqual("indexed", result.outcome)
        chunker.assert_called_once_with(max_tokens=128, overlap_tokens=16)
        persisted = [item for item in db.added if isinstance(item, Chunk)]
        self.assertEqual(
            ["员工应在行程结束后15天内提交报销申请。", "其他条款。"],
            [chunk.content for chunk in persisted],
        )
        self.assertTrue(persisted[0].block_metadata["correction"]["applied"])
        self.assertNotIn("correction", persisted[1].block_metadata)
        self.assertEqual(content_hash(persisted[0].content), persisted[0].content_hash)
        # Embeddings are computed from the corrected text, never from the original.
        self.assertTrue(any("15天" in text for text in embedder.texts))
        self.assertFalse(any("7天" in text for text in embedder.texts))
        self.assertEqual({"applied": 1, "unapplied": 1}, {
            key: version.parse_metadata["corrections"][key] for key in ("applied", "unapplied")
        })


class ReparseChunkingTest(unittest.IsolatedAsyncioTestCase):
    async def test_reparse_stores_document_chunking_on_the_new_candidate(self):
        current = DocumentVersion(
            id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=1, file_path="/tmp/a.pdf",
            file_hash="h", is_current=True, scan_status="clean",
            processing_options={"corrections": [{"content_hash": "x", "content": "y"}]},
        )
        # A pending, corrected candidate exists: its accumulated options win,
        # and the lineage marker is not copied along.
        pending = DocumentVersion(
            id=uuid.uuid4(), document_id=current.document_id, version_no=2, file_path="/tmp/a.pdf",
            processing_options={
                "corrections": [
                    {"content_hash": "x", "content": "y"},
                    {"content_hash": "z", "content": "w"},
                ],
                "derived_from_version_id": str(current.id),
            },
        )
        document = Document(
            id=current.document_id, knowledge_base_id=uuid.uuid4(), filename="a.pdf",
            current_version_id=current.id, status="indexed",
        )
        db = _CorrectionSession(document, current, [], max_version_no=2, newest=pending)
        with patch("app.services.document_service.enqueue_reparse", new=AsyncMock()):
            job = await reparse_document(
                db, document, parser_profile="balanced", actor_id=uuid.uuid4(),
                chunk_max_tokens=300, chunk_overlap_tokens=40,
            )
        created = next(item for item in db.added if isinstance(item, DocumentVersion))
        self.assertEqual(created.id, job.document_version_id)
        self.assertEqual(3, created.version_no)
        self.assertEqual({"max_tokens": 300, "overlap_tokens": 40}, created.processing_options["chunking"])
        self.assertEqual(
            [{"content_hash": "x", "content": "y"}, {"content_hash": "z", "content": "w"}],
            created.processing_options["corrections"],
        )
        self.assertNotIn("derived_from_version_id", created.processing_options)
        self.assertFalse(created.is_current)
        with self.assertRaisesRegex(InvalidProcessingOptions, "chunk_overlap_tokens_out_of_range"):
            await reparse_document(
                db, document, parser_profile="balanced", actor_id=uuid.uuid4(),
                chunk_max_tokens=300, chunk_overlap_tokens=200,
            )

    async def test_reparse_endpoint_maps_invalid_chunking_to_400(self):
        document = Document(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="a.pdf")
        db = AsyncMock()
        db.get = AsyncMock(return_value=document)
        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            patch("app.api.v1.documents._ensure_can_start_job", new=AsyncMock()),
            patch(
                "app.api.v1.documents.document_service.reparse_document",
                new=AsyncMock(side_effect=InvalidProcessingOptions("chunk_max_tokens_out_of_range")),
            ),
            self.assertRaises(HTTPException) as raised,
        ):
            await reparse(
                document.id,
                ReparseRequest(parser_profile="balanced", chunk_max_tokens=5),
                user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                db=db,
            )
        self.assertEqual(400, raised.exception.status_code)
        self.assertEqual("chunk_max_tokens_out_of_range", raised.exception.detail["code"])

    async def test_new_upload_inherits_document_chunking_but_not_corrections(self):
        kb_id = uuid.uuid4()
        current = DocumentVersion(
            id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=1, file_path="/tmp/a.md",
            file_hash="old", processing_options={
                "chunking": {"max_tokens": 200, "overlap_tokens": 20},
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
        self.assertEqual(2, version.version_no)
        self.assertEqual({"chunking": {"max_tokens": 200, "overlap_tokens": 20}}, version.processing_options)


class PreviewPaginationTest(unittest.IsolatedAsyncioTestCase):
    def _fixture(self, count=7):
        now = datetime.now(timezone.utc)
        document = Document(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="制度.pdf",
            mime_type="application/pdf", status="indexed", current_version_id=uuid.uuid4(),
            created_at=now, updated_at=now,
        )
        version = DocumentVersion(
            id=document.current_version_id, document_id=document.id, version_no=3,
            file_path="制度.pdf", is_current=True, index_status="indexed",
            publish_status="published", created_at=now, updated_at=now,
            processing_options={"chunking": {"max_tokens": 256, "overlap_tokens": 32}},
            parse_metadata={"corrections": {"applied": 1, "unapplied": 0}},
        )
        chunks = [
            Chunk(
                id=uuid.uuid4(), document_id=document.id, document_version_id=version.id,
                knowledge_base_id=document.knowledge_base_id, seq=index,
                content=f"片段 {index} " + "内容" * 400, content_hash=f"hash-{index}",
                char_start=index * 10, char_end=index * 10 + 9, token_count=12,
                block_metadata={"correction": {"applied": True}} if index == 2 else {},
                created_at=now, updated_at=now,
            )
            for index in range(count)
        ]
        return document, version, chunks

    async def test_offset_and_limit_page_through_every_chunk(self):
        document, version, chunks = self._fixture()
        db = AsyncMock()
        db.get = AsyncMock(side_effect=[document, version])
        db.scalars = AsyncMock(side_effect=[chunks, []])
        with patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()):
            result = await parse_preview(
                document.id, offset=3, limit=3,
                user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
            )
        self.assertEqual([3, 4, 5], [block.seq for block in result.blocks])
        self.assertEqual(3, result.offset)
        self.assertEqual(3, result.limit)
        self.assertTrue(result.has_more)
        self.assertEqual(7, result.chunk_count)
        self.assertEqual(3, result.version_no)
        self.assertTrue(result.is_current)
        self.assertEqual("published", result.publish_status)
        self.assertEqual({"max_tokens": 256, "overlap_tokens": 32}, result.processing_options["chunking"])
        self.assertEqual({"applied": 1, "unapplied": 0}, result.corrections)
        block = result.blocks[0]
        # The full processed text and its source span are exposed, not a 500-char excerpt.
        self.assertGreater(len(block.content), 500)
        self.assertEqual(block.content[:500], block.snippet)
        self.assertEqual((30, 39, 12, "hash-3"), (block.char_start, block.char_end, block.token_count, block.content_hash))
        self.assertFalse(block.corrected)

    async def test_last_page_reports_no_more_and_marks_corrected_chunks(self):
        document, version, chunks = self._fixture()
        db = AsyncMock()
        db.get = AsyncMock(side_effect=[document, version])
        db.scalars = AsyncMock(side_effect=[chunks, []])
        with patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()):
            result = await parse_preview(
                document.id, offset=0, limit=3,
                user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
            )
        self.assertEqual([False, False, True], [block.corrected for block in result.blocks])
        db.get = AsyncMock(side_effect=[document, version])
        db.scalars = AsyncMock(side_effect=[chunks, []])
        with patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()):
            tail = await parse_preview(
                document.id, offset=6, limit=3,
                user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
            )
        self.assertEqual([6], [block.seq for block in tail.blocks])
        self.assertFalse(tail.has_more)

    async def test_target_chunk_opens_its_page_unless_offset_is_explicit(self):
        document, version, chunks = self._fixture()
        target = chunks[5]
        db = AsyncMock()
        db.get = AsyncMock(side_effect=[document, target, version])
        db.scalars = AsyncMock(side_effect=[chunks, []])
        with patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()):
            result = await parse_preview(
                document.id, chunk_id=target.id, limit=2,
                user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db,
            )
        self.assertEqual(4, result.offset)
        self.assertIn(target.id, [block.chunk_id for block in result.blocks])


if __name__ == "__main__":
    unittest.main()
