import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.ingestion.base import Block, ChunkDraft, ParsedDocument
from app.ingestion.contextualizer import ContextualizationBatchResult
from app.ingestion.contextualizer import build_contextualized_content as deterministic_context
from app.ingestion.pipeline import (
    IngestionVersionState,
    _register_normalized_fingerprint,
    _embed_stage,
    run_ingestion,
)
from app.models.chunk import Chunk
from app.models.document import Document, DocumentFingerprint, DocumentVersion


class FakeIngestionSession:
    def __init__(self, version: DocumentVersion):
        self.version = version
        self.statements = []
        self.added = []
        self.flushed = False

    async def get(self, model, object_id):
        if model is DocumentVersion and object_id == self.version.id:
            return self.version
        return None

    async def execute(self, statement):
        self.statements.append(statement)

    async def scalar(self, statement):
        return None

    async def flush(self):
        self.flushed = True

    def add(self, item):
        self.added.append(item)


class ReuseIngestionSession(FakeIngestionSession):
    def __init__(
        self,
        version: DocumentVersion,
        previous_chunks: list,
        *,
        previous_version: DocumentVersion | None = None,
    ):
        super().__init__(version)
        self.previous_chunks = previous_chunks
        self.previous_version = previous_version

    async def get(self, model, object_id):
        if (
            model is DocumentVersion
            and self.previous_version is not None
            and object_id == self.previous_version.id
        ):
            return self.previous_version
        return await super().get(model, object_id)

    async def scalars(self, statement):
        return self.previous_chunks


class FingerprintSession(FakeIngestionSession, AsyncSession):
    """Small AsyncSession-shaped harness for the normalized fingerprint seam."""

    def __init__(
        self,
        versions: list[DocumentVersion],
        fingerprints: list[DocumentFingerprint] = (),
        *,
        on_flush_error=None,
    ):
        super().__init__(versions[0])
        self.versions = {version.id: version for version in versions}
        self.fingerprints = fingerprints if isinstance(fingerprints, list) else list(fingerprints)
        self.pending_fingerprints = []
        self.commits = 0
        self.rollbacks = 0
        self.transaction_open = False
        self.on_flush_error = on_flush_error

    async def scalar(self, statement):
        self.transaction_open = True
        sql = str(statement)
        if "document_fingerprints" not in sql:
            return None
        params = statement.compile().params
        fingerprint = params.get("fingerprint_1")
        knowledge_base_id = params.get("knowledge_base_id_1")
        candidates = [
            item
            for item in self.fingerprints
            if item.knowledge_base_id == knowledge_base_id
            and item.kind == "normalized_text"
            and item.fingerprint == fingerprint
        ]
        if "document_versions.document_id !=" in sql:
            document_id = params["document_id_1"]
            candidates = [
                item
                for item in candidates
                if self.versions[item.document_version_id].document_id != document_id
            ]
        elif "document_versions.document_id =" in sql:
            document_id = params["document_id_1"]
            candidates = [
                item
                for item in candidates
                if self.versions[item.document_version_id].document_id == document_id
            ]
        elif "document_version_id !=" in sql:
            version_id = params["document_version_id_1"]
            candidates = [item for item in candidates if item.document_version_id != version_id]
        return candidates[0] if candidates else None

    async def get(self, model, object_id, **kwargs):
        if model is DocumentVersion:
            return self.versions.get(object_id)
        return await super().get(model, object_id, **kwargs)

    def add(self, item):
        if isinstance(item, DocumentFingerprint):
            self.pending_fingerprints.append(item)
        else:
            self.added.append(item)

    async def flush(self):
        self.flushed = True
        self.transaction_open = True
        if self.on_flush_error is not None:
            callback = self.on_flush_error
            self.on_flush_error = None
            callback()
            raise IntegrityError("insert", {}, RuntimeError("unique fingerprint"))
        self.fingerprints.extend(self.pending_fingerprints)
        self.pending_fingerprints.clear()

    async def commit(self):
        self.commits += 1
        self.transaction_open = False
        self.fingerprints.extend(self.pending_fingerprints)
        self.pending_fingerprints.clear()

    async def rollback(self):
        self.rollbacks += 1
        self.transaction_open = False
        self.pending_fingerprints.clear()

    def in_transaction(self):
        return self.transaction_open


class FingerprintPipelineSession(FingerprintSession):
    def __init__(self, *args, previous_chunks=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.previous_chunks = list(previous_chunks)

    async def scalars(self, statement):
        return self.previous_chunks


class RollbackExpiringDocument:
    def __init__(self, document_id, knowledge_base_id):
        self._document_id = document_id
        self._knowledge_base_id = knowledge_base_id
        self.expired = False

    @property
    def id(self):
        if self.expired:
            raise AssertionError("document.id was read after rollback")
        return self._document_id

    @property
    def knowledge_base_id(self):
        if self.expired:
            raise AssertionError("document.knowledge_base_id was read after rollback")
        return self._knowledge_base_id


class RollbackExpiringVersion:
    def __init__(self, version_id, normalized_text_hash):
        self._version_id = version_id
        self._normalized_text_hash = normalized_text_hash

    @property
    def id(self):
        return self._version_id

    @property
    def normalized_text_hash(self):
        return self._normalized_text_hash


class FakeEmbedder:
    def __init__(self, dim: int = settings.embedding_dim, value: float = 0.0):
        self.dim = dim
        self.value = value
        self.texts = []
        self.calls = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        self.texts.extend(texts)
        return [[self.value] * self.dim for _ in texts]


class NormalizedFingerprintRegistrationTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _document_versions(*, same_document: bool = True):
        knowledge_base_id = uuid.uuid4()
        first_document_id = uuid.uuid4()
        second_document_id = first_document_id if same_document else uuid.uuid4()
        document = Document(
            id=second_document_id,
            knowledge_base_id=knowledge_base_id,
            filename="policy.md",
            mime_type="text/markdown",
        )
        first = DocumentVersion(
            id=uuid.uuid4(),
            document_id=first_document_id,
            version_no=1,
            file_path="uploads/policy-v1.md",
            normalized_text_hash="normalized-policy",
        )
        target = DocumentVersion(
            id=uuid.uuid4(),
            document_id=second_document_id,
            version_no=2,
            file_path="uploads/policy-v2.md",
            normalized_text_hash="normalized-policy",
        )
        return document, first, target

    @staticmethod
    def _fingerprint(document: Document, version: DocumentVersion, *, kind: str = "normalized_text"):
        return DocumentFingerprint(
            id=uuid.uuid4(),
            knowledge_base_id=document.knowledge_base_id,
            document_version_id=version.id,
            kind=kind,
            fingerprint=(
                "normalized-policy" if kind == "normalized_text" else "exact-file-v1"
            ),
        )

    async def test_s1_same_document_reindex_is_not_duplicate_and_commits_claim(self):
        document, first, target = self._document_versions()
        row = self._fingerprint(document, first)
        db = FingerprintSession([first, target], [row])

        result = await _register_normalized_fingerprint(db, document, target)

        self.assertIsNone(result)
        self.assertEqual(target.id, row.document_version_id)
        self.assertEqual(1, db.commits)

    async def test_s2_embedding_identity_change_still_reaches_normal_index_claim(self):
        document, first, target = self._document_versions()
        first.parse_metadata = {"embedding_fingerprint": "provider-v1"}
        target.parse_metadata = {"embedding_fingerprint": "provider-v2"}
        row = self._fingerprint(document, first)
        db = FingerprintSession([first, target], [row])

        result = await _register_normalized_fingerprint(db, document, target)

        self.assertIsNone(result)
        self.assertEqual(target.id, row.document_version_id)

    async def test_s3_cross_document_same_text_remains_duplicate(self):
        document, first, target = self._document_versions(same_document=False)
        row = self._fingerprint(document, first)
        db = FingerprintSession([first, target], [row])

        result = await _register_normalized_fingerprint(db, document, target)

        self.assertEqual(first.id, result)
        self.assertEqual(first.id, row.document_version_id)

    async def test_s3_pipeline_marks_duplicate_and_skips_provider(self):
        document, first, target = self._document_versions(same_document=False)
        row = self._fingerprint(document, first)
        db = FingerprintSession([first, target], [row])
        preparation = IngestionVersionState(
            version=target,
            parsed=ParsedDocument(blocks=[Block(text="相同正文")]),
            runtime_settings={},
            parser_profile="default",
        )

        with (
            patch(
                "app.ingestion.pipeline._load_parse_normalize_stage",
                new=AsyncMock(return_value=preparation),
            ),
            patch(
                "app.ingestion.pipeline._pipeline_fingerprints",
                side_effect=AssertionError("duplicate must short-circuit before fingerprints"),
            ),
            patch(
                "app.ingestion.pipeline.get_embedder",
                side_effect=AssertionError("duplicate must not call Provider"),
            ),
        ):
            result = await run_ingestion(
                db,
                document,
                version_id=target.id,
                runtime_settings={},
            )

        self.assertEqual("duplicate", result.outcome)
        self.assertEqual(0, result.chunk_count)
        self.assertEqual("skipped", target.index_status)
        self.assertEqual("not_required", target.review_status)
        self.assertEqual(first.id, target.duplicate_of_version_id)

    async def test_s4_integrity_error_fallback_matches_document_scope(self):
        for same_document in (True, False):
            with self.subTest(same_document=same_document):
                document, winner, target = self._document_versions(
                    same_document=same_document
                )
                row = self._fingerprint(document, winner)
                db = FingerprintSession([winner, target], [])
                db.on_flush_error = lambda row=row, db=db: db.fingerprints.append(row)

                result = await _register_normalized_fingerprint(db, document, target)

                expected = None if same_document else winner.id
                self.assertEqual(expected, result)

    async def test_s5_concurrent_same_document_loser_continues_without_duplicate(self):
        document, winner, loser = self._document_versions()
        shared_rows = []
        winner_row = self._fingerprint(document, winner)
        loser_db = FingerprintSession(
            [winner, loser],
            shared_rows,
            on_flush_error=lambda: shared_rows.append(winner_row),
        )

        result = await _register_normalized_fingerprint(loser_db, document, loser)

        self.assertIsNone(result)
        self.assertEqual([winner_row], shared_rows)
        self.assertEqual(1, loser_db.rollbacks)
        self.assertFalse(loser_db.in_transaction())

    async def test_s5_rollback_fallback_uses_cached_identity_values(self):
        document_id = uuid.uuid4()
        knowledge_base_id = uuid.uuid4()
        document = RollbackExpiringDocument(document_id, knowledge_base_id)
        winner = DocumentVersion(
            id=uuid.uuid4(),
            document_id=document_id,
            version_no=1,
            file_path="uploads/policy-v1.md",
            normalized_text_hash="normalized-policy",
        )
        target = RollbackExpiringVersion(uuid.uuid4(), "normalized-policy")
        winner_row = DocumentFingerprint(
            id=uuid.uuid4(),
            knowledge_base_id=knowledge_base_id,
            document_version_id=winner.id,
            kind="normalized_text",
            fingerprint="normalized-policy",
        )
        db = FingerprintSession([winner, target])

        def expose_winner_after_rollback():
            db.fingerprints.append(winner_row)
            document.expired = True

        db.on_flush_error = expose_winner_after_rollback

        result = await _register_normalized_fingerprint(db, document, target)

        self.assertIsNone(result)
        self.assertFalse(db.in_transaction())

    async def test_s5_integrity_error_without_visible_winner_retries_once(self):
        document, _winner, target = self._document_versions()
        db = FingerprintSession([target], [])
        first_flush = True

        def fail_once_without_winner():
            nonlocal first_flush
            if first_flush:
                first_flush = False

        db.on_flush_error = fail_once_without_winner

        result = await _register_normalized_fingerprint(db, document, target)

        self.assertIsNone(result)
        self.assertEqual(1, db.rollbacks)
        self.assertEqual(1, db.commits)
        self.assertEqual(1, len(db.fingerprints))
        self.assertEqual(target.id, db.fingerprints[0].document_version_id)
        self.assertFalse(db.in_transaction())

    async def test_s6_same_normalized_reupload_does_not_touch_exact_file_slot(self):
        document, first, target = self._document_versions()
        normalized = self._fingerprint(document, first)
        exact_file = self._fingerprint(document, first, kind="exact_file")
        db = FingerprintSession([first, target], [normalized, exact_file])

        result = await _register_normalized_fingerprint(db, document, target)

        self.assertIsNone(result)
        self.assertEqual(target.id, normalized.document_version_id)
        self.assertEqual(first.id, exact_file.document_version_id)

    async def test_s6_malformed_pipeline_metadata_fails_closed_to_reembedding(self):
        previous = Chunk(
            id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            document_version_id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            seq=0,
            content="旧正文",
            contextualized_content="旧正文",
            embedding=[0.0] * settings.embedding_dim,
            block_metadata={"_pipeline": None},
        )
        draft = ChunkDraft(
            seq=0,
            content="旧正文",
            heading_path="",
            page_from=1,
            page_to=1,
            char_start=0,
            char_end=3,
            token_count=1,
        )
        embedder = FakeEmbedder(value=1.0)
        with patch("app.ingestion.pipeline.get_embedder", return_value=embedder):
            result = await _embed_stage(
                drafts=[draft],
                previous_for_draft=[previous],
                contextual_texts=["旧正文"],
                force_full_reembed=False,
                embedding_fingerprint="embedding-v1",
                runtime_settings={"embedding_dim": settings.embedding_dim},
                progress_cb=None,
            )

        self.assertEqual(1, len(embedder.calls))
        self.assertEqual(1.0, result.vectors[0][0])

    async def test_s1_s2_pipeline_reindex_passes_fingerprint_gate_before_embedding(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.md"
            file_path.write_text("policy", encoding="utf-8")
            document, first, second = self._document_versions()
            document.current_version_id = first.id
            first.file_path = str(file_path)
            second.file_path = str(file_path)
            draft = ChunkDraft(
                seq=0,
                content="同一份正文",
                heading_path="政策",
                page_from=1,
                page_to=1,
                char_start=0,
                char_end=5,
                token_count=3,
            )
            parsed = ParsedDocument(
                blocks=[Block(text=draft.content)], parser_name="markdown"
            )
            runtime = {
                "enable_llm_contextualizer": False,
                "embedding_provider": "dev",
                "embedding_model": "dev-embedding-v1",
                "embedding_dim": settings.embedding_dim,
                "embedding_base_url": "",
            }

            first_db = FingerprintPipelineSession([first])
            first_embedder = FakeEmbedder()
            with (
                patch("app.ingestion.pipeline.load_and_parse", return_value=parsed),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch("app.ingestion.pipeline.get_embedder", return_value=first_embedder),
            ):
                first_result = await run_ingestion(
                    first_db, document, runtime_settings=runtime
                )

            first_chunk = next(item for item in first_db.added if isinstance(item, Chunk))
            second_db = FingerprintPipelineSession(
                [first, second],
                first_db.fingerprints,
                previous_chunks=[first_chunk],
            )
            with (
                patch("app.ingestion.pipeline.load_and_parse", return_value=parsed),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch(
                    "app.ingestion.pipeline.get_embedder",
                    side_effect=AssertionError("unchanged embedding identity must reuse"),
                ),
            ):
                second_result = await run_ingestion(
                    second_db,
                    document,
                    version_id=second.id,
                    runtime_settings=runtime,
                )

            third = DocumentVersion(
                id=uuid.uuid4(),
                document_id=document.id,
                version_no=3,
                file_path=str(file_path),
                file_hash=second.file_hash,
                normalized_text_hash=second.normalized_text_hash,
            )
            changed_embedder = FakeEmbedder(value=1.0)
            third_db = FingerprintPipelineSession(
                [second, third],
                second_db.fingerprints,
                previous_chunks=[first_chunk],
            )
            with (
                patch("app.ingestion.pipeline.load_and_parse", return_value=parsed),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch("app.ingestion.pipeline.get_embedder", return_value=changed_embedder),
            ):
                third_result = await run_ingestion(
                    third_db,
                    document,
                    version_id=third.id,
                    runtime_settings={
                        **runtime,
                        "embedding_model": "dev-embedding-v2",
                    },
                )

        self.assertEqual("indexed", first_result.outcome)
        self.assertEqual("indexed", second_result.outcome)
        self.assertEqual("indexed", third_result.outcome)
        self.assertEqual(first_chunk.embedding, second_db.added[0].embedding)
        self.assertEqual(1, len(changed_embedder.calls))
        third_chunk = next(item for item in third_db.added if isinstance(item, Chunk))
        self.assertNotEqual(first_chunk.embedding, third_chunk.embedding)

    async def test_s6_file_hash_change_forces_reembedding(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.md"
            file_path.write_text("policy", encoding="utf-8")
            document, first, target = self._document_versions()
            document.current_version_id = first.id
            first.file_path = str(file_path)
            target.file_path = str(file_path)
            first.file_hash = "bytes-v1"
            target.file_hash = "bytes-v2"
            draft = ChunkDraft(
                seq=0,
                content="同一份正文",
                heading_path="政策",
                page_from=1,
                page_to=1,
                char_start=0,
                char_end=5,
                token_count=3,
            )
            parsed = ParsedDocument(
                blocks=[Block(text=draft.content)], parser_name="markdown"
            )
            runtime = {
                "enable_llm_contextualizer": False,
                "embedding_provider": "dev",
                "embedding_model": "dev-embedding-v1",
                "embedding_dim": settings.embedding_dim,
                "embedding_base_url": "",
            }
            first_db = FingerprintPipelineSession([first])
            first_embedder = FakeEmbedder()
            with (
                patch("app.ingestion.pipeline.load_and_parse", return_value=parsed),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch("app.ingestion.pipeline.get_embedder", return_value=first_embedder),
            ):
                first_result = await run_ingestion(
                    first_db, document, runtime_settings=runtime
                )

            first_chunk = next(item for item in first_db.added if isinstance(item, Chunk))
            second_db = FingerprintPipelineSession(
                [first, target],
                first_db.fingerprints,
                previous_chunks=[first_chunk],
            )
            changed_embedder = FakeEmbedder(value=1.0)
            with (
                patch("app.ingestion.pipeline.load_and_parse", return_value=parsed),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch("app.ingestion.pipeline.get_embedder", return_value=changed_embedder),
            ):
                second_result = await run_ingestion(
                    second_db,
                    document,
                    version_id=target.id,
                    runtime_settings=runtime,
                )

        self.assertEqual("indexed", first_result.outcome)
        self.assertEqual("indexed", second_result.outcome)
        self.assertEqual(1, len(changed_embedder.calls))
        second_chunk = next(item for item in second_db.added if isinstance(item, Chunk))
        self.assertNotEqual(first_chunk.embedding, second_chunk.embedding)


class RunIngestionTest(unittest.IsolatedAsyncioTestCase):
    async def test_reindex_cache_ignores_unused_llm_changes_and_invalidates_embedding_only(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.md"
            file_path.write_text("policy", encoding="utf-8")
            document_id = uuid.uuid4()
            first_version_id = uuid.uuid4()
            document = Document(
                id=document_id,
                knowledge_base_id=uuid.uuid4(),
                filename="policy.md",
                mime_type="text/markdown",
                current_version_id=first_version_id,
            )
            first_version = DocumentVersion(
                id=first_version_id,
                document_id=document_id,
                version_no=1,
                file_path=str(file_path),
                file_hash="same-hash",
                is_current=True,
                parser_profile="fast",
            )
            draft = ChunkDraft(
                seq=0,
                content="员工应在行程结束后7天内提交报销申请。",
                heading_path="差旅报销",
                page_from=1,
                page_to=1,
                char_start=0,
                char_end=20,
                token_count=20,
            )
            parsed = ParsedDocument(
                blocks=[Block(text=draft.content)], parser_name="markdown"
            )
            runtime = {
                "enable_llm_contextualizer": False,
                "llm_connection_id": "chat-connection-v1",
                "llm_provider": "provider-v1",
                "llm_model": "chat-v1",
                "embedding_provider": "dev",
                "embedding_model": "dev-embedding",
                "embedding_dim": settings.embedding_dim,
                "embedding_base_url": "",
                "max_prompt_tokens": 6000,
            }
            first_db = FakeIngestionSession(first_version)
            first_embedder = FakeEmbedder()
            with (
                patch("app.ingestion.pipeline.load_and_parse", return_value=parsed),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch("app.ingestion.pipeline.get_embedder", return_value=first_embedder),
            ):
                await run_ingestion(first_db, document, runtime_settings=runtime)

            first_chunk = first_db.added[0]
            second_version = DocumentVersion(
                id=uuid.uuid4(),
                document_id=document_id,
                version_no=2,
                file_path=str(file_path),
                file_hash="same-hash",
                is_current=False,
                parser_profile="fast",
            )
            second_db = ReuseIngestionSession(
                second_version, [first_chunk], previous_version=first_version
            )
            with (
                patch("app.ingestion.pipeline.load_and_parse", return_value=parsed),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch(
                    "app.ingestion.pipeline.get_embedder",
                    side_effect=AssertionError("embedding provider must not be called"),
                ),
            ):
                await run_ingestion(
                    second_db,
                    document,
                    version_id=second_version.id,
                    runtime_settings={
                        **runtime,
                        "llm_connection_id": "chat-connection-v2",
                        "llm_provider": "provider-v2",
                        "llm_model": "chat-v2",
                    },
                )

            third_version = DocumentVersion(
                id=uuid.uuid4(),
                document_id=document_id,
                version_no=3,
                file_path=str(file_path),
                file_hash="same-hash",
                is_current=False,
                parser_profile="fast",
            )
            third_db = ReuseIngestionSession(
                third_version, [first_chunk], previous_version=first_version
            )
            changed_embedding_dim = settings.embedding_dim + 1
            third_embedder = FakeEmbedder(dim=changed_embedding_dim)
            with (
                patch("app.ingestion.pipeline.load_and_parse", return_value=parsed),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch(
                    "app.ingestion.pipeline.build_contextualized_content",
                    side_effect=AssertionError("deterministic context must be reused"),
                ),
                patch(
                    "app.ingestion.pipeline.get_embedder",
                    return_value=third_embedder,
                ),
            ):
                await run_ingestion(
                    third_db,
                    document,
                    version_id=third_version.id,
                    runtime_settings={
                        **runtime,
                        "embedding_model": "dev-embedding-v2",
                        "embedding_dim": changed_embedding_dim,
                    },
                )

        reused = second_db.added[0]
        self.assertEqual(first_chunk.contextualized_content, reused.contextualized_content)
        self.assertEqual(first_chunk.embedding, reused.embedding)
        reembedded = third_db.added[0]
        self.assertEqual(first_chunk.contextualized_content, reembedded.contextualized_content)
        self.assertEqual(1, len(third_embedder.calls))
        self.assertEqual(changed_embedding_dim, len(reembedded.embedding))

    async def test_local_edit_reuses_unchanged_chunks_after_offsets_shift(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "handbook.md"
            file_path.write_text("handbook", encoding="utf-8")
            document_id = uuid.uuid4()
            first_version_id = uuid.uuid4()
            document = Document(
                id=document_id,
                knowledge_base_id=uuid.uuid4(),
                filename="handbook.md",
                mime_type="text/markdown",
                current_version_id=first_version_id,
            )
            first_version = DocumentVersion(
                id=first_version_id,
                document_id=document_id,
                version_no=1,
                file_path=str(file_path),
                file_hash="hash-v1",
                is_current=True,
                parser_profile="fast",
            )
            prefix = "A" * 400

            def draft(seq: int, content: str, start: int) -> ChunkDraft:
                return ChunkDraft(
                    seq=seq,
                    content=content,
                    heading_path="Handbook",
                    page_from=1,
                    page_to=1,
                    char_start=start,
                    char_end=start + len(content),
                    token_count=len(content),
                )

            first_drafts = [
                draft(0, prefix, 0),
                draft(1, "旧的中间段落", 401),
                draft(2, "保持不变的目标段落", 420),
            ]
            second_drafts = [
                draft(0, prefix, 0),
                draft(1, "修改后的中间段落", 401),
                draft(2, "新增段落", 425),
                draft(3, "保持不变的目标段落", 440),
            ]
            first_parsed = ParsedDocument(
                blocks=[Block(text=f"{prefix}旧的中间段落保持不变的目标段落")],
                parser_name="markdown",
            )
            second_parsed = ParsedDocument(
                blocks=[Block(text=f"{prefix}修改后的中间段落新增段落保持不变的目标段落")],
                parser_name="markdown",
            )
            runtime = {
                "enable_llm_contextualizer": False,
                "embedding_provider": "dev",
                "embedding_model": "dev-embedding",
                "embedding_dim": settings.embedding_dim,
                "embedding_base_url": "",
            }

            first_db = FakeIngestionSession(first_version)
            with (
                patch("app.ingestion.pipeline.load_and_parse", return_value=first_parsed),
                patch(
                    "app.ingestion.pipeline.chunk_document", return_value=first_drafts
                ),
                patch(
                    "app.ingestion.pipeline.get_embedder",
                    return_value=FakeEmbedder(),
                ),
            ):
                await run_ingestion(first_db, document, runtime_settings=runtime)

            second_version = DocumentVersion(
                id=uuid.uuid4(),
                document_id=document_id,
                version_no=2,
                file_path=str(file_path),
                file_hash="hash-v2",
                is_current=False,
                parser_profile="fast",
            )
            second_db = ReuseIngestionSession(
                second_version,
                list(first_db.added),
                previous_version=first_version,
            )
            second_embedder = FakeEmbedder()
            with (
                patch("app.ingestion.pipeline.load_and_parse", return_value=second_parsed),
                patch(
                    "app.ingestion.pipeline.chunk_document", return_value=second_drafts
                ),
                patch(
                    "app.ingestion.pipeline.build_contextualized_content",
                    wraps=deterministic_context,
                ) as contextualizer,
                patch(
                    "app.ingestion.pipeline.get_embedder",
                    return_value=second_embedder,
                ),
            ):
                await run_ingestion(
                    second_db,
                    document,
                    version_id=second_version.id,
                    runtime_settings=runtime,
                )

        self.assertEqual(2, contextualizer.call_count)
        self.assertEqual(2, sum(len(call) for call in second_embedder.calls))
        target = next(chunk for chunk in second_db.added if chunk.seq == 3)
        self.assertEqual("保持不变的目标段落", target.content)

    async def test_limits_volcengine_coding_embedding_batches(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "roles.md"
            file_path.write_text("roles", encoding="utf-8")
            document_id = uuid.uuid4()
            version_id = uuid.uuid4()
            document = Document(
                id=document_id,
                knowledge_base_id=uuid.uuid4(),
                filename="roles.md",
                mime_type="text/markdown",
                current_version_id=version_id,
            )
            version = DocumentVersion(
                id=version_id,
                document_id=document_id,
                version_no=1,
                file_path=str(file_path),
                is_current=True,
            )
            db = FakeIngestionSession(version)
            embedder = FakeEmbedder()
            drafts = [
                ChunkDraft(
                    seq=index,
                    content=f"role {index}",
                    heading_path="roles",
                    page_from=0,
                    page_to=0,
                    char_start=index * 10,
                    char_end=index * 10 + 6,
                    token_count=2,
                )
                for index in range(47)
            ]
            runtime_settings = {
                "enable_llm_contextualizer": False,
                "embedding_base_url": "https://ark.cn-beijing.volces.com/api/coding/v3",
                "embedding_dim": settings.embedding_dim,
            }

            with (
                patch(
                    "app.ingestion.pipeline.load_and_parse",
                    return_value=ParsedDocument(blocks=[Block(text="roles")]),
                ),
                patch("app.ingestion.pipeline.chunk_document", return_value=drafts),
                patch("app.ingestion.pipeline.get_embedder", return_value=embedder),
            ):
                await run_ingestion(db, document, runtime_settings=runtime_settings)

        self.assertEqual([8, 8, 8, 8, 8, 7], [len(call) for call in embedder.calls])

    async def test_empty_parse_preserves_current_version_chunks(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.md"
            file_path.write_text("policy", encoding="utf-8")
            document_id = uuid.uuid4()
            version_id = uuid.uuid4()
            document = Document(
                id=document_id,
                knowledge_base_id=uuid.uuid4(),
                filename="policy.md",
                mime_type="text/markdown",
                current_version_id=version_id,
            )
            version = DocumentVersion(
                id=version_id,
                document_id=document_id,
                version_no=2,
                file_path=str(file_path),
                is_current=True,
            )
            db = FakeIngestionSession(version)

            with patch(
                "app.ingestion.pipeline.load_and_parse",
                return_value=ParsedDocument(blocks=[]),
            ):
                result = await run_ingestion(db, document)

        self.assertFalse(db.flushed)
        self.assertEqual([], db.statements)
        self.assertEqual("rejected", result.outcome)
        self.assertEqual("failed", version.quality_status)

    async def test_replaces_current_version_chunks_only_after_preparation(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.md"
            file_path.write_text("policy", encoding="utf-8")
            document_id = uuid.uuid4()
            version_id = uuid.uuid4()
            document = Document(
                id=document_id,
                knowledge_base_id=uuid.uuid4(),
                filename="policy.md",
                mime_type="text/markdown",
                current_version_id=version_id,
            )
            version = DocumentVersion(
                id=version_id,
                document_id=document_id,
                version_no=2,
                file_path=str(file_path),
                is_current=True,
            )
            db = FakeIngestionSession(version)
            draft = ChunkDraft(
                seq=0,
                content="policy",
                heading_path="policy",
                page_from=0,
                page_to=0,
                char_start=0,
                char_end=6,
                token_count=1,
            )

            with (
                patch(
                    "app.ingestion.pipeline.load_and_parse",
                    return_value=ParsedDocument(blocks=[Block(text="policy")]),
                ),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch(
                    "app.ingestion.pipeline.get_embedder",
                    return_value=FakeEmbedder(),
                ),
            ):
                await run_ingestion(
                    db,
                    document,
                    runtime_settings={
                        "enable_llm_contextualizer": False,
                        "embedding_provider": "dev",
                        "embedding_model": "dev-embedding",
                        "embedding_dim": settings.embedding_dim,
                        "embedding_base_url": "",
                    },
                )

        self.assertTrue(db.flushed)
        self.assertEqual(2, len(db.statements))
        sql = "\n".join(str(statement) for statement in db.statements)
        self.assertIn("chunks.document_version_id", sql)
        self.assertIn("document_assets.document_version_id", sql)
        self.assertNotIn("WHERE chunks.document_id", sql)

    async def test_indexes_contextualized_content_for_embedding(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.md"
            file_path.write_text("policy", encoding="utf-8")
            document_id = uuid.uuid4()
            version_id = uuid.uuid4()
            document = Document(
                id=document_id,
                knowledge_base_id=uuid.uuid4(),
                filename="policy.md",
                mime_type="text/markdown",
                current_version_id=version_id,
            )
            version = DocumentVersion(
                id=version_id,
                document_id=document_id,
                version_no=1,
                file_path=str(file_path),
                is_current=True,
            )
            db = FakeIngestionSession(version)
            embedder = FakeEmbedder()
            draft = ChunkDraft(
                seq=0,
                content="员工应在行程结束后7天内提交报销申请。",
                heading_path="差旅报销",
                page_from=1,
                page_to=1,
                char_start=0,
                char_end=20,
                token_count=20,
            )

            with (
                patch(
                    "app.ingestion.pipeline.load_and_parse",
                    return_value=ParsedDocument(
                        blocks=[
                            Block(text="差旅制度说明", heading_path=["制度"], page=1),
                            Block(text=draft.content, heading_path=["制度", "差旅报销"], page=1),
                        ],
                    ),
                ),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch("app.ingestion.pipeline.get_embedder", return_value=embedder),
            ):
                await run_ingestion(db, document)

        self.assertEqual(1, len(db.added))
        chunk = db.added[0]
        self.assertIsNotNone(chunk.contextualized_content)
        self.assertIn("policy.md", chunk.contextualized_content)
        self.assertIn("差旅报销", chunk.contextualized_content)
        self.assertIn(draft.content, chunk.contextualized_content)
        self.assertEqual([chunk.contextualized_content], embedder.texts)

    async def test_docx_screenshots_do_not_reach_the_index(self):
        import io

        import docx
        from PIL import Image

        image = io.BytesIO()
        Image.new("RGB", (10, 10)).save(image, format="PNG")
        image.seek(0)
        source = docx.Document()
        source.add_picture(image)
        source.add_heading("VPN 配置", level=1)
        source.add_paragraph("按下图填写服务器地址。")
        image.seek(0)
        source.add_picture(image)
        source.add_paragraph("保存后点击连接。")
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "vpn.docx"
            source.save(str(file_path))
            document_id = uuid.uuid4()
            version_id = uuid.uuid4()
            document = Document(
                id=document_id,
                knowledge_base_id=uuid.uuid4(),
                filename="vpn.docx",
                mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                current_version_id=version_id,
            )
            version = DocumentVersion(
                id=version_id,
                document_id=document_id,
                version_no=1,
                file_path=str(file_path),
                is_current=True,
            )
            db = FakeIngestionSession(version)
            embedder = FakeEmbedder()

            with patch("app.ingestion.pipeline.get_embedder", return_value=embedder):
                await run_ingestion(db, document)

        chunks = [item for item in db.added if isinstance(item, Chunk)]
        self.assertEqual(1, len(chunks))
        self.assertIn("按下图填写服务器地址。", chunks[0].content)
        self.assertIn("保存后点击连接。", chunks[0].content)
        # A DOCX lands as a candidate for review: context and embedding wait
        # for publication, so the indexed text here is the chunk content.
        self.assertNotIn("[DOCX_IMAGE]", chunks[0].content)
        self.assertEqual(1, len(chunks[0].block_metadata["inline_images"]))
        self.assertIn("image_placeholders_without_text:1", version.parse_warnings)

    async def test_uses_llm_contextualizer_when_setting_enabled(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.md"
            file_path.write_text("policy", encoding="utf-8")
            document_id = uuid.uuid4()
            version_id = uuid.uuid4()
            document = Document(
                id=document_id,
                knowledge_base_id=uuid.uuid4(),
                filename="policy.md",
                mime_type="text/markdown",
                current_version_id=version_id,
            )
            version = DocumentVersion(
                id=version_id,
                document_id=document_id,
                version_no=1,
                file_path=str(file_path),
                is_current=True,
            )
            db = FakeIngestionSession(version)
            embedder = FakeEmbedder()
            embedder_factory = Mock(return_value=embedder)
            draft = ChunkDraft(
                seq=0,
                content="员工应在行程结束后7天内提交报销申请。",
                heading_path="差旅报销",
                page_from=1,
                page_to=1,
                char_start=0,
                char_end=20,
                token_count=20,
            )
            llm_text = "LLM上下文: 该片段说明报销申请提交时限。\n片段: 员工应在行程结束后7天内提交报销申请。"
            llm_contextualizer = AsyncMock(
                return_value=ContextualizationBatchResult(texts=[llm_text], warnings=[])
            )
            runtime_settings = {"enable_llm_contextualizer": True}

            with (
                patch(
                    "app.ingestion.pipeline.load_and_parse",
                    return_value=ParsedDocument(blocks=[Block(text=draft.content)]),
                ),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch("app.ingestion.pipeline.get_embedder", new=embedder_factory),
                patch(
                    "app.ingestion.pipeline.get_effective_settings",
                    new=AsyncMock(return_value=runtime_settings),
                ),
                patch(
                    "app.ingestion.pipeline.build_contextualized_contents_with_llm",
                    new=llm_contextualizer,
                ),
            ):
                await run_ingestion(db, document)

        self.assertEqual([llm_text], embedder.texts)
        self.assertEqual(llm_text, db.added[0].contextualized_content)
        llm_contextualizer.assert_awaited_once()
        embedder_factory.assert_called_once_with(runtime_settings)

    async def test_redacts_pii_before_contextualizer_embedding_and_chunk_persistence(self):
        raw_values = (
            "13800138000",
            "11010519491231002X",
            "4111 1111 1111 1111",
            "alice@example.com",
            "192.168.1.10",
        )
        source = (
            "客户电话 13800138000，身份证 11010519491231002X，"
            "银行卡 4111 1111 1111 1111，邮箱 alice@example.com，"
            "IP 192.168.1.10。此记录用于匿名化边界验证。"
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "customer.txt"
            file_path.write_text(source, encoding="utf-8")
            document_id = uuid.uuid4()
            version_id = uuid.uuid4()
            document = Document(
                id=document_id,
                knowledge_base_id=uuid.uuid4(),
                filename="customer.txt",
                mime_type="text/plain",
                current_version_id=version_id,
            )
            version = DocumentVersion(
                id=version_id,
                document_id=document_id,
                version_no=1,
                file_path=str(file_path),
                is_current=True,
            )
            db = FakeIngestionSession(version)
            embedder = FakeEmbedder()
            captured_contextualizer_payloads: list[str] = []

            async def capture_contextualizer(**kwargs):
                parsed = kwargs["parsed"]
                drafts = kwargs["drafts"]
                payload = "\n".join(
                    [block.text for block in parsed.blocks]
                    + [draft.content for draft in drafts]
                )
                captured_contextualizer_payloads.append(payload)
                return ContextualizationBatchResult(
                    texts=[f"安全上下文：{draft.content}" for draft in drafts],
                    warnings=[],
                )

            runtime_settings = {
                "enable_llm_contextualizer": True,
                "embedding_provider": "dev",
                "embedding_model": "dev-embedding",
                "embedding_dim": settings.embedding_dim,
                "embedding_base_url": "",
            }
            with (
                patch(
                    "app.ingestion.pipeline.build_contextualized_contents_with_llm",
                    new=capture_contextualizer,
                ),
                patch("app.ingestion.pipeline.get_embedder", return_value=embedder),
            ):
                result = await run_ingestion(
                    db,
                    document,
                    runtime_settings=runtime_settings,
                )

        persisted = "\n".join(
            item.content + "\n" + str(item.block_metadata)
            for item in db.added
            if isinstance(item, Chunk)
        )
        transferred = "\n".join(captured_contextualizer_payloads + embedder.texts)
        diagnostics = str(version.parse_metadata) + str(version.parse_warnings)
        self.assertEqual("indexed", result.outcome)
        self.assertTrue(captured_contextualizer_payloads)
        for raw in raw_values:
            self.assertNotIn(raw, transferred)
            self.assertNotIn(raw, persisted)
            self.assertNotIn(raw, diagnostics)

    async def test_candidate_review_path_persists_only_redacted_chunks(self):
        # REV residual（finding-03-15-review §6）：is_current 且 index_status=candidate
        # 的版本对 read/write 用户可见（parse_preview 门），候选阶段必须只持久化
        # 已脱敏内容，且发生在 embedding Provider 阶段之前。
        raw_values = ("张三丰", "13800138000", "alice@example.com")
        source = (
            "联系人：张三丰，电话 13800138000，邮箱 alice@example.com。"
            "此记录用于候选版本脱敏时序验证。"
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "contact.txt"
            file_path.write_text(source, encoding="utf-8")
            version_id = uuid.uuid4()
            document = Document(
                id=uuid.uuid4(),
                knowledge_base_id=uuid.uuid4(),
                filename="contact.txt",
                mime_type="text/plain",
                current_version_id=version_id,
            )
            version = DocumentVersion(
                id=version_id,
                document_id=document.id,
                version_no=1,
                file_path=str(file_path),
                is_current=True,
            )
            db = FakeIngestionSession(version)
            embedder = FakeEmbedder()

            runtime_settings = {
                "enable_llm_contextualizer": True,
                "embedding_provider": "dev",
                "embedding_model": "dev-embedding",
                "embedding_dim": settings.embedding_dim,
                "embedding_base_url": "",
            }
            with patch("app.ingestion.pipeline.get_embedder", return_value=embedder):
                result = await run_ingestion(db, document, runtime_settings=runtime_settings)

        self.assertEqual("review_required", result.outcome)
        self.assertEqual("candidate", version.index_status)
        self.assertTrue(version.is_current)
        self.assertEqual("review_required", version.redaction_status)
        self.assertEqual("pending", version.review_status)
        self.assertEqual([], embedder.texts)
        persisted = "\n".join(
            item.content + "\n" + str(item.block_metadata)
            for item in db.added
            if isinstance(item, Chunk)
        )
        self.assertTrue(persisted)
        for raw in raw_values:
            self.assertNotIn(raw, persisted)

    async def test_rejects_garbled_parse_before_embedding(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.txt"
            file_path.write_bytes(b"\xff" * 64)
            document_id = uuid.uuid4()
            version_id = uuid.uuid4()
            document = Document(
                id=document_id,
                knowledge_base_id=uuid.uuid4(),
                filename="policy.txt",
                mime_type="text/plain",
                current_version_id=version_id,
            )
            version = DocumentVersion(
                id=version_id,
                document_id=document_id,
                version_no=1,
                file_path=str(file_path),
                is_current=True,
            )
            db = FakeIngestionSession(version)

            with patch(
                "app.ingestion.pipeline.load_and_parse",
                return_value=ParsedDocument(blocks=[Block(text="\ufffd" * 64)]),
            ):
                result = await run_ingestion(db, document)

        self.assertEqual("rejected", result.outcome)
        candidates = [item for item in db.added if isinstance(item, Chunk)]
        self.assertTrue(candidates)
        self.assertTrue(all(item.embedding is None and item.fts_vector is None for item in candidates))

    async def test_rejects_duplicate_chunks_before_embedding(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.md"
            file_path.write_text("policy", encoding="utf-8")
            document_id = uuid.uuid4()
            version_id = uuid.uuid4()
            document = Document(
                id=document_id,
                knowledge_base_id=uuid.uuid4(),
                filename="policy.md",
                mime_type="text/markdown",
                current_version_id=version_id,
            )
            version = DocumentVersion(
                id=version_id,
                document_id=document_id,
                version_no=1,
                file_path=str(file_path),
                is_current=True,
            )
            db = FakeIngestionSession(version)
            duplicate = ChunkDraft(
                seq=0,
                content="同一段内容不应被重复写入索引。",
                heading_path="",
                page_from=0,
                page_to=0,
                char_start=0,
                char_end=15,
                token_count=15,
            )

            with (
                patch(
                    "app.ingestion.pipeline.load_and_parse",
                    return_value=ParsedDocument(blocks=[Block(text=duplicate.content)]),
                ),
                patch("app.ingestion.pipeline.chunk_document", return_value=[duplicate, duplicate]),
            ):
                with self.assertRaises(RuntimeError) as exc:
                    await run_ingestion(db, document)

        self.assertIn("duplicate", str(exc.exception).lower())
        self.assertEqual([], db.added)
