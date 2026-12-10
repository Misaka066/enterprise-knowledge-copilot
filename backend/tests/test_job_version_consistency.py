import unittest
import uuid
from unittest.mock import AsyncMock, patch

from arq import Retry
from app.models.document import Document, DocumentVersion
from app.models.ingest_job import IngestJob
from app.models.setting import AppSetting
from app.schemas.document import IngestJobOut
from app.worker.tasks import ingest_document


class WorkerSession:
    def __init__(
        self,
        document: Document,
        versions: list[DocumentVersion],
        jobs: list[IngestJob],
    ) -> None:
        self.document = document
        self.versions = {version.id: version for version in versions}
        self.jobs = {job.id: job for job in jobs}
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, model, object_id, **kwargs):
        if model is IngestJob:
            return self.jobs.get(object_id)
        if model is Document and object_id == self.document.id:
            return self.document
        if model is DocumentVersion:
            return self.versions.get(object_id)
        return None

    async def scalars(self, statement):
        return list(self.versions.values())

    async def execute(self, statement):
        for version in self.versions.values():
            version.is_current = False
        return None

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        return None

    async def flush(self):
        return None


class VersionPromotionTest(unittest.IsolatedAsyncioTestCase):
    def test_job_schema_and_orm_expose_version_identity_invariants(self) -> None:
        self.assertIn("document_version_id", IngestJobOut.model_fields)
        self.assertIn(
            "ck_app_settings_no_secret_keys",
            {constraint.name for constraint in AppSetting.__table__.constraints},
        )
        self.assertIn(
            "ck_ingest_jobs_target_identity",
            {constraint.name for constraint in IngestJob.__table__.constraints},
        )
        self.assertFalse(DocumentVersion.__table__.c.is_current.default.arg)

    async def test_each_job_owns_its_version_and_completion_is_monotonic(self) -> None:
        document_id = uuid.uuid4()
        v1 = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=1, is_current=True
        )
        v2 = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=2, is_current=False
        )
        v3 = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=3, is_current=False
        )
        document = Document(
            id=document_id,
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
            current_version_id=v1.id,
            status="indexed",
        )
        older_job = IngestJob(
            id=uuid.uuid4(),
            document_id=document_id,
            document_version_id=v2.id,
            type="ingest",
            status="pending",
            progress=0,
            attempts=0,
        )
        newer_job = IngestJob(
            id=uuid.uuid4(),
            document_id=document_id,
            document_version_id=v3.id,
            type="ingest",
            status="pending",
            progress=0,
            attempts=0,
        )
        session = WorkerSession(document, [v1, v2, v3], [older_job, newer_job])

        with (
            patch("app.worker.tasks.SessionLocal", return_value=session),
            patch("app.worker.tasks.run_ingestion", new=AsyncMock(return_value=1)) as run,
            patch(
                "app.worker.tasks.get_effective_settings",
                new=AsyncMock(return_value={"graph_auto_build": False}),
            ),
        ):
            await ingest_document({}, str(newer_job.id))
            await ingest_document({}, str(older_job.id))

        self.assertEqual([v3.id, v2.id], [call.kwargs["version_id"] for call in run.await_args_list])
        self.assertEqual("completed", newer_job.status)
        self.assertEqual("completed", older_job.status)
        self.assertEqual(v3.id, document.current_version_id)
        self.assertTrue(v3.is_current)
        self.assertFalse(v1.is_current)
        self.assertFalse(v2.is_current)

    async def test_final_promotion_commit_failure_requests_arq_retry(self) -> None:
        document_id = uuid.uuid4()
        v1 = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=1, is_current=True
        )
        v2 = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=2, is_current=False
        )
        document = Document(
            id=document_id,
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
            current_version_id=v1.id,
            status="indexed",
        )
        job = IngestJob(
            id=uuid.uuid4(),
            document_id=document_id,
            document_version_id=v2.id,
            type="ingest",
            status="pending",
            progress=0,
            attempts=0,
        )

        class FinalCommitFailureSession(WorkerSession):
            async def commit(self):
                self.commits += 1
                if self.commits == 2:
                    self.document.current_version_id = v1.id
                    self.document.status = "indexed"
                    v1.is_current = True
                    v2.is_current = False
                    job.status = "running"
                    raise RuntimeError("promotion commit failed")

        session = FinalCommitFailureSession(document, [v1, v2], [job])
        with (
            patch("app.worker.tasks.SessionLocal", return_value=session),
            patch("app.worker.tasks.run_ingestion", new=AsyncMock(return_value=1)),
        ):
            with self.assertRaises(Retry):
                await ingest_document({"job_try": 1}, str(job.id))

        self.assertEqual("failed", job.status)
        self.assertEqual(v1.id, document.current_version_id)
        self.assertEqual(3, session.commits)


if __name__ == "__main__":
    unittest.main()
