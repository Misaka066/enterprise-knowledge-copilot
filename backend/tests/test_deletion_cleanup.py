import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.api.v1.knowledge_bases import delete_kb, get_deletion_impact
from app.models.document import Document
from app.models.knowledge_base import KnowledgeBase
from app.services import document_service


def _document(kb_id: uuid.UUID) -> Document:
    return Document(
        id=uuid.uuid4(),
        knowledge_base_id=kb_id,
        filename="policy.md",
        mime_type="text/markdown",
        status="indexed",
    )


class CleanupSession:
    def __init__(
        self,
        *,
        kb: KnowledgeBase | None = None,
        documents: list[Document] | None = None,
        scalar_results: list[int] | None = None,
        fail_commit: bool = False,
    ):
        self.kb = kb
        self.documents = documents or []
        # _deletion_impact 依次统计 documents/conversations/agent_runs/
        # active_agent_runs/service_tickets/unreconciled_external_writes。
        self.scalar_results = list(scalar_results or [])
        self.executed = []
        self.added = []
        self.deleted = []
        self.commits = 0
        self.fail_commit = fail_commit

    async def get(self, model, object_id):
        if model is KnowledgeBase and self.kb is not None and object_id == self.kb.id:
            return self.kb
        return None

    async def scalar(self, statement):
        return self.scalar_results.pop(0) if self.scalar_results else 0

    async def scalars(self, statement):
        return self.documents

    async def execute(self, statement):
        self.executed.append(statement)

    def add(self, item):
        self.added.append(item)

    async def delete(self, item):
        self.deleted.append(item)

    async def commit(self):
        self.commits += 1
        if self.fail_commit:
            raise RuntimeError("commit failed")


def _executed_sql(db: CleanupSession) -> str:
    return "\n".join(str(statement).lower() for statement in db.executed)


class DeletionCleanupTest(unittest.IsolatedAsyncioTestCase):
    async def test_delete_document_cleans_dependencies_before_document(self) -> None:
        document = _document(uuid.uuid4())
        db = CleanupSession()

        file_paths = await document_service.delete_document_with_dependencies(db, document)

        sql = _executed_sql(db)
        for table in (
            "entity_mentions",
            "citations",
            "chunks",
            "ingest_jobs",
            "document_versions",
        ):
            self.assertIn(table, sql)
        self.assertLess(sql.index("delete from ingest_jobs"), sql.index("delete from chunks"))
        self.assertEqual([document], db.deleted)
        self.assertEqual(0, db.commits)
        self.assertEqual([], file_paths)

    async def test_delete_kb_cleans_all_dependencies_before_kb(self) -> None:
        kb = KnowledgeBase(
            id=uuid.uuid4(),
            name="制度库",
            description="制度",
            embedding_model="dev-embedding",
            status="active",
        )
        document = _document(kb.id)
        db = CleanupSession(kb=kb, documents=[document])
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")

        with (
            patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()),
            patch(
                "app.api.v1.knowledge_bases.record_audit_log", new_callable=AsyncMock
            ) as audit,
        ):
            await delete_kb(kb.id, user=actor, db=db)

        sql = _executed_sql(db)
        for table in (
            "entity_mentions",
            "citations",
            "chunks",
            "ingest_jobs",
            "document_versions",
            "feedbacks",
            "messages",
            "conversations",
            "eval_questions",
            "eval_runs",
            "relations",
            "entities",
            "permissions",
        ):
            self.assertIn(table, sql)
        conversation_delete = next(
            str(statement).lower()
            for statement in db.executed
            if str(statement).lower().startswith("delete from conversations")
        )
        self.assertIn("conversations.id in", conversation_delete)
        self.assertIn("conversation_knowledge_bases.knowledge_base_id", conversation_delete)
        self.assertEqual([document, kb], db.deleted)
        self.assertEqual(1, db.commits)
        self.assertEqual("knowledge_base.deleted", audit.await_args.kwargs["action"])
        self.assertIn("agent_runs", audit.await_args.kwargs["metadata"])

    async def test_delete_kb_blocked_while_agent_runs_active(self) -> None:
        kb = KnowledgeBase(
            id=uuid.uuid4(),
            name="制度库",
            description="",
            embedding_model="dev-embedding",
            status="active",
        )
        # documents/conversations/agent_runs/active/service_tickets/unreconciled
        db = CleanupSession(kb=kb, scalar_results=[5, 1, 2, 2, 0, 0])

        with patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()):
            with self.assertRaises(HTTPException) as raised:
                await delete_kb(
                    kb.id, user=SimpleNamespace(id=uuid.uuid4(), role="admin"), db=db
                )

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual(
            "knowledge_base_active_agent_runs", raised.exception.detail["code"]
        )
        self.assertEqual([], db.deleted)
        self.assertEqual(0, db.commits)

    async def test_delete_kb_blocked_while_external_writes_unreconciled(self) -> None:
        kb = KnowledgeBase(
            id=uuid.uuid4(),
            name="制度库",
            description="",
            embedding_model="dev-embedding",
            status="active",
        )
        db = CleanupSession(kb=kb, scalar_results=[0, 0, 3, 0, 1, 1])

        with patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()):
            with self.assertRaises(HTTPException) as raised:
                await delete_kb(
                    kb.id, user=SimpleNamespace(id=uuid.uuid4(), role="admin"), db=db
                )

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual(
            "knowledge_base_unreconciled_external_writes",
            raised.exception.detail["code"],
        )
        self.assertEqual([], db.deleted)
        self.assertEqual(0, db.commits)

    async def test_deletion_impact_reports_all_cascade_counts(self) -> None:
        kb = KnowledgeBase(
            id=uuid.uuid4(),
            name="制度库",
            description="",
            embedding_model="dev-embedding",
            status="active",
        )
        db = CleanupSession(kb=kb, scalar_results=[5, 2, 3, 1, 4, 1])

        with patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()):
            impact = await get_deletion_impact(
                kb.id, user=SimpleNamespace(id=uuid.uuid4(), role="admin"), db=db
            )

        self.assertEqual(
            {
                "knowledge_base_id": str(kb.id),
                "documents": 5,
                "conversations": 2,
                "agent_runs": 3,
                "active_agent_runs": 1,
                "service_tickets": 4,
                "unreconciled_external_writes": 1,
            },
            impact,
        )

    async def test_delete_document_keeps_files_when_commit_fails(self) -> None:
        import tempfile
        from pathlib import Path

        from app.models.document import DocumentVersion

        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.md"
            file_path.write_text("content", encoding="utf-8")
            document = _document(uuid.uuid4())
            version = DocumentVersion(
                id=uuid.uuid4(),
                document_id=document.id,
                version_no=1,
                file_path=str(file_path),
            )
            db = CleanupSession(documents=[])

            async def scalars(statement):
                return [version]

            db.scalars = scalars

            with patch.object(document_service.settings, "upload_dir", tmp_dir):
                file_paths = await document_service.delete_document_with_dependencies(db, document)
                with self.assertRaises(RuntimeError):
                    db.fail_commit = True
                    await db.commit()

            self.assertTrue(file_path.exists())
            self.assertEqual([str(file_path)], file_paths)


if __name__ == "__main__":
    unittest.main()
