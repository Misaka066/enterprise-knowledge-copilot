"""W-05 and G-11 against a migrated PostgreSQL database.

Opt-in like the other PostgreSQL gates: set ``TEST_POSTGRES_DATABASE_URL`` to
a disposable database whose name contains ``test``, upgraded to head.
Retrieval is replaced by a direct read of the served chunks so the test needs
no provider; the served-version filter, the snapshot and the anchors all run
as in production.
"""

from __future__ import annotations

import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.evaluation.anchors import ANCHOR_QUOTE_NOT_FOUND, LEGACY_CHUNKS_NOT_SERVED
from app.models.chunk import Chunk
from app.models.conversation import Conversation, Message, MessageTrace
from app.models.document import Document, DocumentVersion
from app.models.eval import EvalQuestion
from app.models.feedback import FeedbackCase
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.models.workspace import Workspace
from app.retrieval.vector_search import Candidate, served_version_condition
from app.services.chat_service import _store_turn_trace
from app.services.eval_service import run_eval
from app.services.message_trace_service import delete_expired_message_traces

DATABASE_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "")
RUNTIME = {"vector_top_k": 8, "keyword_top_k": 8, "rrf_k": 60, "rerank_top_k": 8}


def _served_retrieve(sessions):
    async def retrieve(db, query, kb_ids, *, top_k, runtime_settings, preview_version_ids=None):
        async with sessions() as read_db:
            chunks = list(await read_db.scalars(
                select(Chunk).join(Document, Document.id == Chunk.document_id)
                .where(Chunk.knowledge_base_id.in_(kb_ids), served_version_condition(preview_version_ids))
                .order_by(Chunk.seq)
            ))
        return [
            Candidate(chunk_id=chunk.id, document_id=chunk.document_id,
                      document_version_id=chunk.document_version_id,
                      knowledge_base_id=chunk.knowledge_base_id, seq=chunk.seq, content=chunk.content,
                      heading_path=chunk.heading_path, page_from=1, page_to=1, score=1.0)
            for chunk in chunks
        ][:top_k]

    return retrieve


@unittest.skipUnless(DATABASE_URL, "TEST_POSTGRES_DATABASE_URL is not configured")
class PostgresAnchorAndTraceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        database_name = DATABASE_URL.rsplit("/", 1)[-1].split("?", 1)[0]
        if "test" not in database_name.casefold():
            self.skipTest("requires a disposable test database")
        self.engine = create_async_engine(DATABASE_URL, pool_size=4, max_overflow=0)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as db:
            self.user = User(email=f"w05-{uuid.uuid4()}@example.com", hashed_password="x", role="user")
            db.add(self.user)
            await db.flush()
            self.workspace = Workspace(name=f"W05 {uuid.uuid4()}", owner_id=self.user.id)
            db.add(self.workspace)
            await db.flush()
            self.kb = KnowledgeBase(workspace_id=self.workspace.id, name=f"KB {uuid.uuid4()}", embedding_model="dev")
            db.add(self.kb)
            await db.commit()

    async def asyncTearDown(self) -> None:
        async with self.sessions() as db:
            await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == self.kb.id))
            await db.execute(delete(Conversation).where(Conversation.workspace_id == self.workspace.id))
            await db.execute(delete(FeedbackCase).where(FeedbackCase.workspace_id == self.workspace.id))
            await db.execute(delete(Workspace).where(Workspace.id == self.workspace.id))
            await db.execute(delete(User).where(User.id == self.user.id))
            await db.commit()
        await self.engine.dispose()

    async def _version(self, db, document, number, texts, *, current, publish_status="published"):
        version = DocumentVersion(document_id=document.id, version_no=number, file_path=f"v{number}",
                                  index_status="indexed", publish_status=publish_status, is_current=current,
                                  normalized_text_hash=str(hash(tuple(texts))))
        db.add(version)
        await db.flush()
        await self._chunks(db, document, version, texts)
        if current:
            document.current_version_id = version.id
        return version

    async def _chunks(self, db, document, version, texts):
        for seq, text in enumerate(texts):
            db.add(Chunk(document_id=document.id, document_version_id=version.id,
                         knowledge_base_id=self.kb.id, seq=seq, content=text, heading_path="差旅"))
        await db.flush()

    async def _run(self, **options):
        with (
            patch("app.services.eval_service.get_effective_settings", new=AsyncMock(return_value=RUNTIME)),
            patch("app.services.eval_service.retrieve", new=_served_retrieve(self.sessions)),
        ):
            async with self.sessions() as db:
                return await run_eval(db, self.kb.id, **options)

    @staticmethod
    def _rows(run):
        return {row["question"]: row for row in run.detail["questions"]}

    async def test_reindex_keeps_anchor_recall_and_version_changes_are_labelled(self) -> None:
        texts = ["差旅报销：行程结束后 7 天内提交报销申请。", "借款须在 30 天内归还。"]
        async with self.sessions() as db:
            document = Document(knowledge_base_id=self.kb.id, filename="差旅.md", status="ready")
            db.add(document)
            await db.flush()
            v1 = await self._version(db, document, 1, texts, current=True)
            first_chunk = await db.scalar(select(Chunk.id).where(Chunk.document_version_id == v1.id, Chunk.seq == 0))
            db.add_all([
                EvalQuestion(knowledge_base_id=self.kb.id, question="报销多久提交?",
                             evidence_anchors=[{"document_id": str(document.id), "quote": "7 天内提交报销申请"}]),
                EvalQuestion(knowledge_base_id=self.kb.id, question="旧题：报销多久提交?",
                             expected_chunk_ids=[str(first_chunk)]),
            ])
            await db.commit()

        first = await self._run()
        self.assertEqual({"hit"}, {row["failure_reason"] for row in first.detail["questions"]})
        self.assertEqual([{"document_id": str(document.id), "version_id": str(v1.id), "version_no": 1,
                           "text_sha256": v1.normalized_text_hash}],
                         first.config["served_versions"])

        # Re-index v1: same text, new chunk ids.
        async with self.sessions() as db:
            await db.execute(delete(Chunk).where(Chunk.document_version_id == v1.id))
            await self._chunks(db, document, v1, texts)
            await db.commit()
        second = await self._run()
        rows = self._rows(second)
        self.assertEqual("hit", rows["报销多久提交?"]["failure_reason"])
        self.assertNotEqual(
            self._rows(first)["报销多久提交?"]["expected_chunk_ids"], rows["报销多久提交?"]["expected_chunk_ids"]
        )
        self.assertEqual(LEGACY_CHUNKS_NOT_SERVED, rows["旧题：报销多久提交?"]["unscorable_reason"])
        self.assertEqual(1.0, second.recall_at_k)
        self.assertEqual(first.id, second.baseline_run_id)
        self.assertFalse(second.comparison["knowledge_changed"])

        # The reindex endpoint mints a new version with the same text: other
        # version id, same knowledge, still compared as quality.
        async with self.sessions() as db:
            document = await db.get(Document, document.id)
            (await db.get(DocumentVersion, v1.id)).is_current = False
            await db.flush()
            v2 = await self._version(db, document, 2, texts, current=True)
            await db.commit()
        reindexed = await self._run()
        self.assertEqual(str(v2.id), reindexed.config["served_versions"][0]["version_id"])
        self.assertEqual(second.config["served_versions_sha256"], reindexed.config["served_versions_sha256"])
        self.assertFalse(reindexed.comparison["knowledge_changed"])
        self.assertEqual("hit", self._rows(reindexed)["报销多久提交?"]["failure_reason"])

        # Publishing v3 with other text changes the knowledge: deltas are
        # labelled, not gated.
        async with self.sessions() as db:
            document = await db.get(Document, document.id)
            (await db.get(DocumentVersion, v2.id)).is_current = False
            await db.flush()
            await self._version(db, document, 3, ["差旅报销：行程结束后 7 天内提交报销申请，附发票。"], current=True)
            await db.commit()
        third = await self._run()
        self.assertTrue(third.comparison["knowledge_changed"])
        self.assertNotEqual(second.config["served_versions_sha256"], third.config["served_versions_sha256"])

    async def test_anchor_suggestions_read_the_database_without_writing(self) -> None:
        from scripts.suggest_eval_anchors import _collect

        async with self.sessions() as db:
            document = Document(knowledge_base_id=self.kb.id, filename="差旅.md", status="ready")
            db.add(document)
            await db.flush()
            v1 = await self._version(db, document, 1, ["行程结束后 7 天内提交报销申请。"], current=True)
            chunk_id = await db.scalar(select(Chunk.id).where(Chunk.document_version_id == v1.id))
            question = EvalQuestion(knowledge_base_id=self.kb.id, question="报销多久提交?",
                                    expected_chunk_ids=[str(chunk_id)])
            db.add(question)
            await db.commit()

        # The script opens its own session; point it at the test database.
        with patch("app.db.SessionLocal", self.sessions):
            payload = await _collect(self.kb.id)
        [row] = payload["questions"]
        self.assertEqual((str(question.id), True), (row["question_id"], row["ready"]))
        self.assertEqual(str(document.id), row["proposed_evidence_anchors"][0]["document_id"])
        async with self.sessions() as db:
            unchanged = await db.get(EvalQuestion, question.id)
            self.assertIsNone(unchanged.evidence_anchors)

    async def test_preview_version_serves_only_its_own_run_and_is_never_a_baseline(self) -> None:
        async with self.sessions() as db:
            document = Document(knowledge_base_id=self.kb.id, filename="差旅.md", status="ready")
            db.add(document)
            await db.flush()
            await self._version(db, document, 1, ["行程结束后 7 天内提交报销申请。"], current=True)
            pending = await self._version(db, document, 2, ["行程结束后 5 天内提交报销申请。"],
                                          current=False, publish_status="pending")
            db.add(EvalQuestion(knowledge_base_id=self.kb.id, question="报销多久提交?",
                                evidence_anchors=[{"document_id": str(document.id), "quote": "5 天内提交"}]))
            await db.commit()

        ordinary = await self._run()
        self.assertEqual(ANCHOR_QUOTE_NOT_FOUND, ordinary.detail["questions"][0]["unscorable_reason"])
        preview = await self._run(preview_version_ids=[pending.id])
        self.assertEqual("hit", preview.detail["questions"][0]["failure_reason"])
        self.assertTrue(preview.config["preview"])
        self.assertEqual(str(pending.id), preview.config["served_versions"][0]["version_id"])
        self.assertTrue(preview.comparison["knowledge_changed"])
        after = await self._run()
        self.assertEqual(ordinary.id, after.baseline_run_id)

    async def test_traces_cascade_with_messages_and_expire_unless_a_case_holds_them(self) -> None:
        now = datetime.now(timezone.utc)
        async with self.sessions() as db:
            conversation = Conversation(workspace_id=self.workspace.id, user_id=self.user.id)
            db.add(conversation)
            await db.flush()
            messages = [Message(conversation_id=conversation.id, role="assistant", content=f"a{i}") for i in range(5)]
            db.add_all(messages)
            await db.flush()
            for message in messages:
                await _store_turn_trace(db, message.id, {"trace_version": 1, "route": "simple"})
            # A second trace for one message violates the unique key; the
            # savepoint keeps the answer's transaction usable.
            await _store_turn_trace(db, messages[0].id, {"trace_version": 1})
            await db.commit()
            await db.execute(
                MessageTrace.__table__.update()
                .where(MessageTrace.message_id.in_([m.id for m in messages[1:]]))
                .values(expires_at=now - timedelta(days=1))
            )
            ancient = now - timedelta(days=45)
            db.add_all([
                FeedbackCase(workspace_id=self.workspace.id, message_id=messages[2].id, status="open"),
                FeedbackCase(workspace_id=self.workspace.id, message_id=messages[3].id, status="resolved",
                             resolved_at=now - timedelta(days=5)),
                FeedbackCase(workspace_id=self.workspace.id, message_id=messages[4].id, status="resolved",
                             resolved_at=ancient),
            ])
            await db.commit()

        async with self.sessions() as db:
            self.assertEqual(2, await delete_expired_message_traces(db, now=now))
            kept = set(await db.scalars(
                select(MessageTrace.message_id).where(MessageTrace.message_id.in_([m.id for m in messages]))
            ))
            # Not yet expired, held by an open case, held by a recent close.
            self.assertEqual({messages[0].id, messages[2].id, messages[3].id}, kept)
            await db.execute(delete(Message).where(Message.id == messages[0].id))
            await db.commit()
            self.assertEqual(0, await db.scalar(
                select(func.count()).select_from(MessageTrace).where(MessageTrace.message_id == messages[0].id)
            ))


if __name__ == "__main__":
    unittest.main()
