import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

from app.api.v1.documents import reindex as reindex_api, reparse as reparse_api
from app.models.document import Document, DocumentVersion
from app.models.ingest_job import IngestJob
from app.schemas.document import ReparseRequest
from app.services.document_service import (
    create_document_with_upload,
    reindex_document,
    reparse_document,
)


class FakeSession:
    def __init__(self, version: DocumentVersion):
        self.version = version
        self.added = []
        self.commits = 0

    async def get(self, model, object_id, **kwargs):
        if model is Document and object_id == self.version.document_id:
            return next(
                (item for item in self.added if isinstance(item, Document)),
                None,
            )
        if model is DocumentVersion and object_id == self.version.id:
            return self.version
        return None

    async def scalar(self, statement):
        if "max(document_versions.version_no)" in str(statement).lower():
            return self.version.version_no
        return self.version

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        return None


class UploadSession:
    def __init__(self):
        self.added = []
        self.commits = 0

    async def scalar(self, statement):
        return None

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for item in self.added:
            if getattr(item, "id", None) is None:
                item.id = uuid.uuid4()

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        return None


class FailedInitialIngestSession(FakeSession):
    """A failed first ingest has a stored version, but no current version."""

    async def scalar(self, statement):
        sql = str(statement).lower()
        if "max(document_versions.version_no)" in sql:
            return self.version.version_no
        if "document_versions.is_current is true" in sql:
            return None
        if "order by document_versions.version_no desc" in sql:
            return self.version
        return None


class ReindexDocumentTest(unittest.IsolatedAsyncioTestCase):
    async def test_reindex_uses_latest_uploaded_version_after_initial_ingest_failure(self):
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="failed.md",
            mime_type="text/markdown",
            current_version_id=None,
            status="failed",
        )
        uploaded_version = DocumentVersion(
            id=uuid.uuid4(),
            document_id=document.id,
            version_no=1,
            file_path="uploads/failed.md",
            file_hash="failed-hash",
            size_bytes=128,
            page_count=0,
            is_current=False,
        )
        db = FailedInitialIngestSession(uploaded_version)

        with patch("app.services.document_service.enqueue_reindex", new=AsyncMock()):
            job = await reindex_document(db, document)

        self.assertEqual("reindex", job.type)
        new_version = next(obj for obj in db.added if isinstance(obj, DocumentVersion))
        self.assertEqual(2, new_version.version_no)
        self.assertEqual(uploaded_version.file_path, new_version.file_path)

    async def test_reparse_uses_latest_uploaded_version_after_initial_ingest_failure(self):
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="failed.md",
            mime_type="text/markdown",
            current_version_id=None,
            status="failed",
        )
        uploaded_version = DocumentVersion(
            id=uuid.uuid4(),
            document_id=document.id,
            version_no=1,
            file_path="uploads/failed.md",
            file_hash="failed-hash",
            size_bytes=128,
            page_count=0,
            is_current=False,
        )
        db = FailedInitialIngestSession(uploaded_version)

        with patch("app.services.document_service.enqueue_reparse", new=AsyncMock()):
            job = await reparse_document(db, document, parser_profile="balanced")

        self.assertEqual("reparse", job.type)
        new_version = next(obj for obj in db.added if isinstance(obj, DocumentVersion))
        self.assertEqual(2, new_version.version_no)
        self.assertEqual(uploaded_version.file_path, new_version.file_path)

    async def test_upload_marks_job_failed_when_enqueue_fails(self):
        import tempfile

        from app.config import settings

        db = UploadSession()

        with tempfile.TemporaryDirectory() as tmp_dir:
            with (
                patch.object(settings, "upload_dir", tmp_dir),
                patch(
                    "app.services.document_service.enqueue_ingest",
                    new=AsyncMock(side_effect=RuntimeError("redis down")),
                ),
            ):
                with self.assertRaises(RuntimeError):
                    await create_document_with_upload(
                        db,
                        uuid.uuid4(),
                        "policy.md",
                        "text/markdown",
                        b"policy",
                    )

        documents = [obj for obj in db.added if isinstance(obj, Document)]
        jobs = [obj for obj in db.added if isinstance(obj, IngestJob)]
        self.assertEqual(1, len(documents))
        self.assertEqual(1, len(jobs))
        self.assertEqual("failed", documents[0].status)
        self.assertEqual("failed", jobs[0].status)
        self.assertIn("redis down", jobs[0].error or "")
        self.assertEqual(2, db.commits)

    async def test_reindex_clones_current_version_before_enqueueing(self):
        document_id = uuid.uuid4()
        current_version_id = uuid.uuid4()
        document = Document(
            id=document_id,
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
            mime_type="text/markdown",
            current_version_id=current_version_id,
            status="indexed",
        )
        current_version = DocumentVersion(
            id=current_version_id,
            document_id=document_id,
            version_no=3,
            file_path="uploads/policy.md",
            file_hash="abc",
            size_bytes=128,
            page_count=2,
            is_current=True,
        )
        db = FakeSession(current_version)

        with patch("app.services.document_service.enqueue_reindex", new=AsyncMock()) as enqueue:
            job = await reindex_document(db, document)

        new_versions = [obj for obj in db.added if isinstance(obj, DocumentVersion)]
        self.assertEqual(1, len(new_versions))
        new_version = new_versions[0]
        self.assertEqual(document_id, new_version.document_id)
        self.assertEqual(4, new_version.version_no)
        self.assertEqual("uploads/policy.md", new_version.file_path)
        self.assertEqual("abc", new_version.file_hash)
        self.assertEqual(128, new_version.size_bytes)
        self.assertEqual(2, new_version.page_count)
        self.assertFalse(new_version.is_current)
        self.assertTrue(current_version.is_current)
        self.assertEqual(current_version_id, document.current_version_id)
        self.assertEqual("indexed", document.status)
        self.assertIsInstance(job, IngestJob)
        self.assertEqual(new_version.id, job.document_version_id)
        enqueue.assert_awaited_once_with(str(job.id))

    async def test_reindex_marks_job_failed_when_enqueue_fails(self):
        document_id = uuid.uuid4()
        current_version_id = uuid.uuid4()
        document = Document(
            id=document_id,
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
            mime_type="text/markdown",
            current_version_id=current_version_id,
            status="indexed",
        )
        current_version = DocumentVersion(
            id=current_version_id,
            document_id=document_id,
            version_no=3,
            file_path="uploads/policy.md",
            file_hash="abc",
            size_bytes=128,
            page_count=2,
            is_current=True,
        )
        db = FakeSession(current_version)

        with patch(
            "app.services.document_service.enqueue_reindex",
            new=AsyncMock(side_effect=RuntimeError("redis down")),
        ):
            with self.assertRaises(RuntimeError):
                await reindex_document(db, document)

        jobs = [obj for obj in db.added if isinstance(obj, IngestJob)]
        self.assertEqual(1, len(jobs))
        self.assertEqual("failed", jobs[0].status)
        self.assertIn("redis down", jobs[0].error or "")
        self.assertEqual("indexed", document.status)
        self.assertEqual(2, db.commits)


class _ApiSession:
    def __init__(self, document: Document) -> None:
        self.document = document

    async def get(self, model, object_id):
        if model is Document and object_id == self.document.id:
            return self.document
        return None


class DocumentGovernanceApiTest(unittest.IsolatedAsyncioTestCase):
    """finding-06: reindex/reparse mint new versions and re-evaluate governance,
    so they must be owner-only to prevent a write user from retrying around a
    review_required / rejected / failed version's approval gate."""

    def _document(self) -> Document:
        return Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
            current_version_id=None,
        )

    async def test_reindex_requires_owner_permission(self) -> None:
        document = self._document()
        permission = AsyncMock()
        job = AsyncMock(return_value=IngestJob(id=uuid.uuid4(), type="reindex"))
        with (
            patch("app.api.v1.documents.require_kb_permission", new=permission),
            patch("app.api.v1.documents._ensure_can_start_job", new=AsyncMock()),
            patch("app.api.v1.documents.document_service.reindex_document", new=job),
        ):
            await reindex_api(
                document.id,
                user=SimpleNamespace(id=uuid.uuid4()),
                db=_ApiSession(document),
            )
        permission.assert_awaited_once_with(
            document.knowledge_base_id, ANY, ANY, levels=("owner",)
        )

    async def test_reparse_requires_owner_permission(self) -> None:
        document = self._document()
        permission = AsyncMock()
        job = AsyncMock(return_value=IngestJob(id=uuid.uuid4(), type="reparse"))
        with (
            patch("app.api.v1.documents.require_kb_permission", new=permission),
            patch("app.api.v1.documents._ensure_can_start_job", new=AsyncMock()),
            patch("app.api.v1.documents.document_service.reparse_document", new=job),
        ):
            await reparse_api(
                document.id,
                ReparseRequest(parser_profile="balanced"),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=_ApiSession(document),
            )
        permission.assert_awaited_once_with(
            document.knowledge_base_id, ANY, ANY, levels=("owner",)
        )
