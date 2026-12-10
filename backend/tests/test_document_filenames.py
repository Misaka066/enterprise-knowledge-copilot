from __future__ import annotations

from pathlib import Path
import hashlib
import tempfile
from types import SimpleNamespace
import unittest
import unicodedata
import uuid
from unittest.mock import ANY, AsyncMock, patch

from fastapi import HTTPException

from app.api.v1.documents import rename_document as rename_document_api
from app.config import settings
from app.models.audit import AuditLog
from app.models.ingest_job import IngestJob
from app.models.document import Document, DocumentFingerprint, DocumentVersion
from app.schemas.document import DocumentRenameRequest
from app.services.document_service import (
    DocumentDuplicate,
    DocumentNameConflict,
    InvalidFilename,
    create_document_with_upload,
    rename_document,
    sanitize_filename,
)


class FilenameNormalizationTest(unittest.TestCase):
    def test_preserves_chinese_filename(self) -> None:
        self.assertEqual(
            "企业差旅与报销制度.md",
            sanitize_filename("企业差旅与报销制度.md"),
        )

    def test_normalizes_unicode_and_removes_path_segments(self) -> None:
        decomposed = unicodedata.normalize("NFD", "员工Café制度.pdf")

        self.assertEqual("员工Café制度.pdf", sanitize_filename(decomposed))
        self.assertEqual("制度.pdf", sanitize_filename("..\\..//制度.pdf"))
        self.assertEqual("制度.pdf", sanitize_filename("部门／制度.pdf"))

    def test_removes_control_and_bidi_format_characters(self) -> None:
        self.assertEqual(
            "财务制度_.pdf",
            sanitize_filename("财务\u202e制度?.pdf"),
        )

    def test_rejects_filename_without_a_stem(self) -> None:
        with self.assertRaises(InvalidFilename):
            sanitize_filename(".pdf")

    def test_truncates_long_filename_and_preserves_extension(self) -> None:
        filename = sanitize_filename(f"{'制' * 400}.pdf")

        self.assertLessEqual(len(filename), 180)
        self.assertTrue(filename.endswith(".pdf"))


class UploadSession:
    def __init__(self) -> None:
        self.added: list[object] = []

    async def scalar(self, _statement):
        return None

    def add(self, item: object) -> None:
        self.added.append(item)

    async def flush(self) -> None:
        for item in self.added:
            if hasattr(item, "id") and getattr(item, "id", None) is None:
                setattr(item, "id", uuid.uuid4())

    async def commit(self) -> None:
        return None

    async def refresh(self, _item: object) -> None:
        return None


class DuplicateUploadSession(UploadSession):
    def __init__(self, duplicate: object) -> None:
        super().__init__()
        self.duplicate = duplicate

    async def scalar(self, statement):
        if "document_fingerprints" in str(statement):
            return self.duplicate
        return None


class RenameSession:
    def __init__(self, document: Document, *, conflict: Document | None = None) -> None:
        self.document = document
        self.conflict = conflict
        self.added: list[object] = []
        self.commits = 0

    async def get(self, model, object_id, **_kwargs):
        if model is Document and object_id == self.document.id:
            return self.document
        return None

    async def scalar(self, _statement):
        return self.conflict

    def add(self, item: object) -> None:
        self.added.append(item)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, _item: object) -> None:
        return None


class DocumentFilenameServiceTest(unittest.IsolatedAsyncioTestCase):
    async def test_exact_file_duplicate_still_fails_before_upload_write(self) -> None:
        kb_id = uuid.uuid4()
        duplicate = DocumentFingerprint(
            id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            document_version_id=uuid.uuid4(),
            kind="exact_file",
            fingerprint=hashlib.sha256(b"same bytes").hexdigest(),
        )
        session = DuplicateUploadSession(duplicate)

        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch.object(settings, "upload_dir", tmp_dir),
            self.assertRaises(DocumentDuplicate) as raised,
        ):
            await create_document_with_upload(
                session,
                kb_id,
                "policy.md",
                "text/markdown",
                b"same bytes",
                enqueue_job=False,
            )

        self.assertEqual("document_duplicate", str(raised.exception))
        self.assertEqual([], session.added)

    async def test_new_upload_uses_opaque_storage_path(self) -> None:
        session = UploadSession()
        kb_id = uuid.uuid4()

        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch.object(settings, "upload_dir", tmp_dir),
            patch(
                "app.services.document_service.enqueue_ingest",
                new=AsyncMock(),
            ),
        ):
            document = await create_document_with_upload(
                session,
                kb_id,
                "企业制度.md",
                "text/markdown",
                b"content",
            )

            version = next(
                item for item in session.added if isinstance(item, DocumentVersion)
            )
            path = Path(version.file_path)
            self.assertEqual(str(document.id), path.parent.name)
            self.assertEqual("v1.md", path.name)
            self.assertNotIn("企业制度", version.file_path)
            self.assertEqual(b"content", path.read_bytes())

    async def test_pending_scan_persists_quarantine_without_enqueue(self) -> None:
        session = UploadSession()
        enqueue = AsyncMock()
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch.object(settings, "upload_dir", tmp_dir),
            patch("app.services.document_service.enqueue_ingest", new=enqueue),
        ):
            await create_document_with_upload(
                session,
                uuid.uuid4(),
                "pending.md",
                "text/markdown",
                b"pending scan",
                scan_status="pending",
                enqueue_job=False,
            )

        version = next(item for item in session.added if isinstance(item, DocumentVersion))
        job = next(item for item in session.added if isinstance(item, IngestJob))
        self.assertEqual("pending", version.scan_status)
        self.assertEqual("pending", job.status)
        enqueue.assert_not_awaited()

    async def test_rename_preserves_identity_and_records_audit(self) -> None:
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="travel_policy.md",
            mime_type="text/markdown",
            status="indexed",
            current_version_id=uuid.uuid4(),
        )
        session = RenameSession(document)
        actor_id = uuid.uuid4()

        renamed = await rename_document(
            session,
            document,
            filename="企业差旅与报销制度.md",
            actor_id=actor_id,
        )

        self.assertIs(renamed, document)
        self.assertEqual("企业差旅与报销制度.md", renamed.filename)
        self.assertEqual(1, session.commits)
        audit = next(item for item in session.added if isinstance(item, AuditLog))
        self.assertEqual("document.rename", audit.action)
        self.assertEqual(
            hashlib.sha256(b"travel_policy.md").hexdigest(),
            audit.details["old_filename_hash"],
        )
        self.assertEqual(
            hashlib.sha256("企业差旅与报销制度.md".encode()).hexdigest(),
            audit.details["new_filename_hash"],
        )

    async def test_rename_rejects_extension_change(self) -> None:
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
        )

        with self.assertRaises(InvalidFilename):
            await rename_document(
                RenameSession(document),
                document,
                filename="policy.pdf",
                actor_id=uuid.uuid4(),
            )

    async def test_rename_rejects_existing_name(self) -> None:
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
        )
        conflict = Document(
            id=uuid.uuid4(),
            knowledge_base_id=document.knowledge_base_id,
            filename="制度.md",
        )

        with self.assertRaises(DocumentNameConflict):
            await rename_document(
                RenameSession(document, conflict=conflict),
                document,
                filename="制度.md",
                actor_id=uuid.uuid4(),
            )


class RenameApiSession:
    def __init__(self, document: Document) -> None:
        self.document = document

    async def get(self, model, object_id):
        if model is Document and object_id == self.document.id:
            return self.document
        return None

    async def scalars(self, statement):
        # Applicability successor lookup (I-07): nothing replaces this document.
        return []

    async def execute(self, statement):
        # Served-conflict lookup (I-07): no other documents in the knowledge base.
        return _NoRows()


class _NoRows:
    def all(self) -> list:
        return []


class DocumentRenameApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_rename_endpoint_requires_write_and_returns_document(self) -> None:
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
            current_version_id=None,
        )
        permission = AsyncMock()
        rename = AsyncMock(return_value=document)

        with (
            patch("app.api.v1.documents.require_kb_permission", new=permission),
            patch("app.api.v1.documents.document_service.rename_document", new=rename),
        ):
            result = await rename_document_api(
                document.id,
                DocumentRenameRequest(filename="制度.md"),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=RenameApiSession(document),
            )

        self.assertIs(result, document)
        permission.assert_awaited_once_with(
            document.knowledge_base_id,
            ANY,
            ANY,
            levels=("write", "owner"),
        )
        rename.assert_awaited_once()

    async def test_rename_endpoint_maps_name_conflict(self) -> None:
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
        )

        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            patch(
                "app.api.v1.documents.document_service.rename_document",
                new=AsyncMock(side_effect=DocumentNameConflict()),
            ),
            self.assertRaises(HTTPException) as raised,
        ):
            await rename_document_api(
                document.id,
                DocumentRenameRequest(filename="制度.md"),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=RenameApiSession(document),
            )

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual("document_filename_conflict", raised.exception.detail["code"])

    async def test_rename_endpoint_maps_extension_change(self) -> None:
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
        )

        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            patch(
                "app.api.v1.documents.document_service.rename_document",
                new=AsyncMock(
                    side_effect=InvalidFilename(
                        "filename_extension_change_not_allowed"
                    )
                ),
            ),
            self.assertRaises(HTTPException) as raised,
        ):
            await rename_document_api(
                document.id,
                DocumentRenameRequest(filename="policy.pdf"),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=RenameApiSession(document),
            )

        self.assertEqual(400, raised.exception.status_code)
        self.assertEqual(
            "filename_extension_change_not_allowed",
            raised.exception.detail["code"],
        )


class DocumentUploadApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_upload_with_unusable_filename_returns_400_invalid_filename(self) -> None:
        """L7 回归:空/点空格文件名不再静默 fallback 'untitled',而是 400。"""
        from app.api.v1.documents import upload_document

        class _Upload:
            filename = " .. "
            content_type = "text/plain"

        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            self.assertRaises(HTTPException) as raised,
        ):
            await upload_document(
                uuid.uuid4(),
                file=_Upload(),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=object(),
            )

        self.assertEqual(400, raised.exception.status_code)
        self.assertEqual("invalid_filename", raised.exception.detail["code"])

if __name__ == "__main__":
    unittest.main()
