"""U-02: a reader checks one citation against its section."""

import unittest
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.api.v1.citations import citation_context
from app.models.chunk import Chunk
from app.models.conversation import Citation, Conversation, Message
from app.models.document import Document, DocumentVersion
from app.models.knowledge_base import KnowledgeBase


class _Session:
    def __init__(self, objects, section=()):
        self.objects = {(type(item), item.id): item for item in objects}
        self.section = list(section)
        self.statements = []

    async def get(self, model, object_id, **_kwargs):
        return self.objects.get((model, object_id))

    async def scalars(self, statement):
        self.statements.append(statement)
        sql = str(statement)
        if "supersedes_document_id IN" in sql:
            return []
        return self.section

    async def execute(self, statement):
        self.statements.append(statement)
        rows = [
            (item.document_id, item.version_no)
            for (model, _), item in self.objects.items()
            if model is DocumentVersion and item.is_current
        ]
        return SimpleNamespace(all=lambda: rows)


def _fixture(*, version_current=True, heading="报销 > 时限", chunk_seq=5, section_seqs=range(2, 9)):
    kb = KnowledgeBase(id=uuid.uuid4(), name="财务库", workspace_id=uuid.uuid4())
    document = Document(
        id=uuid.uuid4(), knowledge_base_id=kb.id, filename="报销制度.md",
        applicability_note="", effective_until=date(2000, 1, 1),
    )
    version = DocumentVersion(
        id=uuid.uuid4(), document_id=document.id, version_no=1, file_path="x",
        is_current=version_current, index_status="indexed", publish_status="published",
    )
    if version_current:
        document.current_version_id = version.id
    else:
        current = DocumentVersion(
            id=uuid.uuid4(), document_id=document.id, version_no=2, file_path="y",
            is_current=True, index_status="indexed", publish_status="published",
        )
        document.current_version_id = current.id
    section = [
        Chunk(
            id=uuid.uuid4(), document_id=document.id, document_version_id=version.id,
            knowledge_base_id=kb.id, seq=seq, content=f"第{seq}段", heading_path=heading,
            page_from=1, page_to=1, block_type="table" if seq == chunk_seq else "text",
            source_ref=f"p1#{seq}",
        )
        for seq in section_seqs
    ]
    chunk = next(item for item in section if item.seq == chunk_seq)
    conversation = Conversation(id=uuid.uuid4(), user_id=uuid.uuid4(), workspace_id=kb.workspace_id)
    message = Message(id=uuid.uuid4(), conversation_id=conversation.id, role="assistant", content="")
    citation = Citation(
        id=uuid.uuid4(), message_id=message.id, chunk_id=chunk.id, snippet="保存的片段",
        heading_path=heading, page=1, source_knowledge_base_id=kb.id,
        source_document_id=document.id, source_document_version_id=version.id,
        source_filename="报销制度.md", source_version_no=1, source_knowledge_base_name="财务库",
    )
    objects = [kb, document, version, chunk, conversation, message, citation]
    if not version_current:
        objects.append(current)
    return SimpleNamespace(
        kb=kb, document=document, version=version, chunk=chunk, section=section,
        citation=citation, db=_Session(objects, section),
    )


def _context(user_id=None):
    return SimpleNamespace(user=SimpleNamespace(id=user_id or uuid.uuid4(), role="user"), demo_session_id=None)


def _permission(owner: bool):
    async def check(kb_id, user, db, levels=("read", "write", "owner")):
        if levels == ("owner",) and not owner:
            raise HTTPException(status_code=403, detail="owner only")

    return AsyncMock(side_effect=check)


class CitationContextTest(unittest.IsolatedAsyncioTestCase):
    async def _call(self, fixture, *, owner=False, window=2, access=None, permission=None):
        with (
            patch(
                "app.api.v1.citations.chat_service.require_conversation_access",
                new=access or AsyncMock(return_value=[fixture.kb.id]),
            ),
            patch("app.api.v1.citations.require_kb_permission", new=permission or _permission(owner)),
        ):
            return await citation_context(
                fixture.citation.id, window=window, context=_context(), db=fixture.db
            )

    async def test_reader_sees_cited_block_within_its_section(self):
        fixture = _fixture()
        result = await self._call(fixture)
        self.assertTrue(result.context_available)
        self.assertEqual([3, 4, 5, 6, 7], [block.seq for block in result.blocks])
        self.assertEqual([5], [block.seq for block in result.blocks if block.cited])
        self.assertEqual("table", next(block for block in result.blocks if block.cited).block_type)
        self.assertTrue(result.more_before)
        self.assertTrue(result.more_after)
        self.assertEqual("current", result.version_status)
        self.assertEqual("expired", result.applicability.status)
        self.assertFalse(result.can_download_original)
        section_sql = str(
            fixture.db.statements[-1].compile(dialect=postgresql.dialect())
        )
        # Bounded to the version and the window; the heading check is the walk.
        self.assertIn("chunks.document_version_id = ", section_sql)
        self.assertIn("chunks.seq >= ", section_sql)
        self.assertIn("chunks.seq <= ", section_sql)

    async def test_section_edges_are_reported(self):
        fixture = _fixture(section_seqs=range(4, 7))
        result = await self._call(fixture, window=3)
        self.assertEqual([4, 5, 6], [block.seq for block in result.blocks])
        self.assertFalse(result.more_before)
        self.assertFalse(result.more_after)

    async def test_window_zero_returns_only_the_cited_block(self):
        fixture = _fixture()
        result = await self._call(fixture, window=0)
        self.assertEqual([5], [block.seq for block in result.blocks])

    async def test_historical_version_falls_back_to_snapshot_for_readers(self):
        fixture = _fixture(version_current=False)
        fixture.version.publish_status = "superseded"
        result = await self._call(fixture)
        self.assertFalse(result.context_available)
        self.assertEqual("historical_version", result.unavailable_reason)
        self.assertEqual("outdated", result.version_status)
        self.assertEqual(2, result.current_version_no)
        self.assertEqual("保存的片段", result.snapshot)
        self.assertEqual([], result.blocks)

    async def test_owner_may_open_historical_version_and_download(self):
        fixture = _fixture(version_current=False)
        fixture.version.publish_status = "superseded"
        result = await self._call(fixture, owner=True)
        self.assertTrue(result.context_available)
        self.assertTrue(result.can_download_original)

    async def test_deleted_source_keeps_snapshot(self):
        fixture = _fixture()
        fixture.citation.chunk_id = None
        result = await self._call(fixture)
        self.assertFalse(result.context_available)
        self.assertEqual("source_deleted", result.unavailable_reason)
        self.assertEqual("deleted", result.version_status)
        self.assertEqual("报销制度.md", result.filename)
        self.assertIsNone(result.applicability)

    async def test_conversation_access_is_checked_before_anything_else(self):
        fixture = _fixture()
        access = AsyncMock(side_effect=HTTPException(status_code=404, detail="Conversation not found"))
        permission = _permission(owner=True)
        with self.assertRaises(HTTPException) as raised:
            await self._call(fixture, access=access, permission=permission)
        self.assertEqual(404, raised.exception.status_code)
        permission.assert_not_awaited()

    async def test_lost_kb_read_permission_denies_even_snapshot_details(self):
        fixture = _fixture()
        permission = AsyncMock(side_effect=HTTPException(status_code=403, detail="denied"))
        with self.assertRaises(HTTPException) as raised:
            await self._call(fixture, permission=permission)
        self.assertEqual(403, raised.exception.status_code)

    async def test_section_stops_at_a_subsection(self):
        fixture = _fixture(section_seqs=range(2, 9))
        # seq 3 belongs to another heading: the run before the cited block is
        # only seq 4, and nothing beyond the subsection is pulled in.
        next(item for item in fixture.section if item.seq == 3).heading_path = "报销 > 附表"
        result = await self._call(fixture, window=3)
        self.assertEqual([4, 5, 6, 7, 8], [block.seq for block in result.blocks])
        self.assertFalse(result.more_before)

    async def test_someone_elses_citation_looks_missing(self):
        fixture = _fixture()
        access = AsyncMock(side_effect=HTTPException(status_code=404, detail="Conversation not found"))
        with self.assertRaises(HTTPException) as raised:
            await self._call(fixture, access=access)
        self.assertEqual("Citation not found", raised.exception.detail)

    async def test_legacy_citation_without_source_identity_is_404(self):
        fixture = _fixture()
        fixture.citation.chunk_id = None
        fixture.citation.source_document_id = None
        with self.assertRaises(HTTPException) as raised:
            await self._call(fixture)
        self.assertEqual(404, raised.exception.status_code)

    async def test_unknown_citation_is_404(self):
        fixture = _fixture()
        with self.assertRaises(HTTPException) as raised:
            await citation_context(uuid.uuid4(), window=2, context=_context(), db=fixture.db)
        self.assertEqual(404, raised.exception.status_code)


if __name__ == "__main__":
    unittest.main()
