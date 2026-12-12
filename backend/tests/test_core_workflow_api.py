import unittest
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.api.v1.knowledge_bases import get_graph_stats, get_kb, list_kbs
from app.api.v1.agent_runs import list_agent_runs
from app.api.v1.chat import get_conversation, list_workspace_conversations
from app.api.v1.documents import parse_preview
from app.deps import AuthContext
from app.api.v1.ingest_jobs import list_jobs
from app.models.agent import AgentRun
from app.models.chunk import Chunk
from app.models.conversation import Citation, Conversation, Message
from app.models.document import Document, DocumentVersion
from app.schemas.document import DocumentOut
from app.models.knowledge_base import KnowledgeBase


def _context(user: SimpleNamespace) -> AuthContext:
    return AuthContext(user=user, demo_session_id=None, expires_at=datetime.max.replace(tzinfo=timezone.utc))


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def one_or_none(self):
        return self._rows[0] if self._rows else None


class _ExecuteSession:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        return _Rows(self.rows)


class _ScalarsSession:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []

    async def scalars(self, statement):
        self.statements.append(statement)
        return self.rows


class _ConversationSession:
    def __init__(self, conversation, messages, citation_rows):
        self.conversation = conversation
        self.messages = messages
        self.citation_rows = citation_rows
        self.statements = []

    async def get(self, model, object_id):
        if model is Conversation and object_id == self.conversation.id:
            return self.conversation
        return None

    async def scalars(self, statement):
        self.statements.append(statement)
        sql = str(statement)
        if "conversation_knowledge_bases.knowledge_base_id" in sql:
            return [self.conversation.knowledge_base_id]
        if "knowledge_bases.id" in sql:
            return [self.conversation.knowledge_base_id]
        if "feedback_cases" in sql:
            return []
        if "documents.supersedes_document_id IN" in sql:
            return []
        return self.messages

    async def execute(self, statement):
        self.statements.append(statement)
        sql = str(statement)
        if "conversation_knowledge_bases.conversation_id" in sql and "citations" not in sql:
            return _Rows([(
                self.conversation.id,
                self.conversation.knowledge_base_id,
                "报销知识库",
            )])
        if "FROM citations" not in sql and "document_versions.version_no" in sql:
            return _Rows(getattr(self, "current_version_rows", []))
        return _Rows(self.citation_rows)


class CoreWorkflowApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_demo_session_cannot_read_graph_stats(self) -> None:
        permission = AsyncMock()
        db = SimpleNamespace(scalar=AsyncMock())

        with patch(
            "app.api.v1.knowledge_bases.require_kb_permission", new=permission
        ):
            with self.assertRaises(HTTPException) as raised:
                await get_graph_stats(
                    uuid.uuid4(),
                    user=SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=True),
                    db=db,
                )

        self.assertEqual(403, raised.exception.status_code)
        self.assertEqual("demo_capability_denied", raised.exception.detail["code"])
        permission.assert_not_awaited()
        db.scalar.assert_not_awaited()

    async def test_jobs_no_parameter_behavior_keeps_full_ordered_list(self) -> None:
        db = _ScalarsSession([])
        with patch(
            "app.api.v1.ingest_jobs.require_kb_permission", new=AsyncMock()
        ):
            result = await list_jobs(
                uuid.uuid4(), status_filter=None, document_id=None,
                latest_per_document=False, limit=None, offset=0,
                user=SimpleNamespace(), db=db,
            )

        self.assertEqual([], result)
        sql = str(db.statements[0])
        self.assertNotIn("row_number", sql.lower())
        self.assertNotIn(" LIMIT ", sql)
        self.assertNotIn(" OFFSET ", sql)

    async def test_jobs_support_latest_per_document_filters_and_pagination(self) -> None:
        db = _ScalarsSession([])
        document_id = uuid.uuid4()
        with patch(
            "app.api.v1.ingest_jobs.require_kb_permission", new=AsyncMock()
        ):
            await list_jobs(
                uuid.uuid4(), status_filter="running", document_id=document_id,
                latest_per_document=True, limit=50, offset=100,
                user=SimpleNamespace(), db=db,
            )

        sql = str(
            db.statements[0].compile(compile_kwargs={"literal_binds": True})
        ).lower()
        self.assertIn("row_number() over", sql)
        self.assertIn("ingest_jobs.status = 'running'", sql)
        self.assertIn(document_id.hex, sql)
        self.assertIn("limit 50", sql)
        self.assertIn("offset 100", sql)

    async def test_knowledge_base_list_is_enriched_and_filterable(self) -> None:
        workspace_id = uuid.uuid4()
        now = datetime.now(timezone.utc)
        kb = KnowledgeBase(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            name="员工手册",
            description="制度资料",
            embedding_model="embed-v1",
            status="active",
            created_at=now,
            updated_at=now,
        )
        db = _ExecuteSession([(kb, "人力资源", 12, "write")])
        user = SimpleNamespace(id=uuid.uuid4(), role="user")

        with (
            patch(
                "app.api.v1.knowledge_bases.accessible_kb_ids",
                new=AsyncMock(return_value=[kb.id]),
            ),
            patch(
                "app.api.v1.knowledge_bases.get_feature_flags",
                new=AsyncMock(return_value={"enable_graphrag": True}),
            ),
        ):
            result = await list_kbs(
                q="员工",
                workspace_id=workspace_id,
                status_filter="active",
                limit=25,
                offset=5,
                user=user,
                db=db,
            )

        self.assertEqual(1, len(result))
        self.assertEqual("人力资源", result[0].workspace_name)
        self.assertEqual(12, result[0].document_count)
        self.assertEqual("write", result[0].current_user_permission)
        self.assertEqual(
            ["retrieval_debug", "evaluation", "graph"], result[0].enabled_tools
        )
        self.assertFalse(result[0].can_manage_members)
        self.assertEqual(now, result[0].updated_at)
        sql = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("knowledge_bases.workspace_id", sql)
        self.assertIn("knowledge_bases.status = 'active'", sql)
        self.assertIn("lower(knowledge_bases.name) LIKE lower('%员工%')", sql)
        self.assertIn("LIMIT 25", sql)
        self.assertIn("OFFSET 5", sql)

    async def test_same_named_knowledge_bases_keep_workspace_identity(self) -> None:
        now = datetime.now(timezone.utc)
        first = KnowledgeBase(
            id=uuid.uuid4(), workspace_id=uuid.uuid4(), name="产品规范",
            description="", embedding_model="embed-v1", status="active",
            created_at=now, updated_at=now,
        )
        second = KnowledgeBase(
            id=uuid.uuid4(), workspace_id=uuid.uuid4(), name="产品规范",
            description="", embedding_model="embed-v1", status="active",
            created_at=now, updated_at=now,
        )
        db = _ExecuteSession([
            (first, "国内产品部", 4, "read"),
            (second, "海外产品部", 7, "owner"),
        ])
        user = SimpleNamespace(id=uuid.uuid4(), role="user")

        with (
            patch(
                "app.api.v1.knowledge_bases.accessible_kb_ids",
                new=AsyncMock(return_value=[first.id, second.id]),
            ),
            patch(
                "app.api.v1.knowledge_bases.get_feature_flags",
                new=AsyncMock(return_value={"enable_graphrag": False}),
            ),
        ):
            result = await list_kbs(
                q=None, workspace_id=None, status_filter=None, limit=None, offset=0,
                user=user, db=db,
            )

        self.assertEqual(
            [("产品规范", "国内产品部"), ("产品规范", "海外产品部")],
            [(item.name, item.workspace_name) for item in result],
        )
        sql = str(db.statements[0])
        self.assertNotIn(" LIMIT ", sql)

    async def test_admin_single_knowledge_base_is_reported_as_owner(self) -> None:
        now = datetime.now(timezone.utc)
        kb = KnowledgeBase(
            id=uuid.uuid4(), workspace_id=uuid.uuid4(), name="审计制度",
            description="", embedding_model="embed-v1", status="active",
            created_at=now, updated_at=now,
        )
        db = _ExecuteSession([(kb, "合规", 3, "read")])

        with (
            patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()),
            patch(
                "app.api.v1.knowledge_bases.get_feature_flags",
                new=AsyncMock(return_value={"enable_graphrag": False}),
            ),
        ):
            result = await get_kb(
                kb.id,
                user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
                db=db,
            )

        self.assertEqual("owner", result.current_user_permission)
        self.assertEqual("合规", result.workspace_name)
        self.assertTrue(result.can_manage_members)

    async def test_agent_run_list_is_owner_isolated_and_summarized(self) -> None:
        user_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        now = datetime.now(timezone.utc)
        run = AgentRun(
            id=uuid.uuid4(), knowledge_base_id=kb_id, workspace_id=workspace_id,
            user_id=user_id, input="创建 VPN 工单", status="awaiting_approval",
            trace_id="trace-list", result={}, error=None,
            created_at=now, updated_at=now,
        )
        db = _ExecuteSession([(run, True, None, None, None, 0.125)])

        with patch(
            "app.api.v1.agent_runs.accessible_kb_ids",
            new=AsyncMock(return_value=[kb_id]),
        ):
            result = await list_agent_runs(
                knowledge_base_id=kb_id,
                status_filter="awaiting_approval",
                limit=10,
                offset=0,
                context=_context(SimpleNamespace(id=user_id, role="user")),
                db=db,
            )

        self.assertEqual(1, len(result))
        self.assertTrue(result[0].pending_approval)
        self.assertEqual(0.0, result[0].model_cost)  # Non-admin task history hides billing telemetry.
        self.assertEqual("trace-list", result[0].trace_id)
        compiled = db.statements[0].compile()
        self.assertIn(user_id, compiled.params.values())
        self.assertIn(kb_id, compiled.params.values())
        sql = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("agent_runs.status = 'awaiting_approval'", sql)
        self.assertIn("agent_runs.updated_at DESC", sql)
        self.assertIn("LIMIT 10", sql)

    async def test_admin_pending_approval_queue_shows_all_pending(self) -> None:
        """admin 可看到普通 pending；Demo pending 必须保留指派复核者筛选。"""
        admin_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        run = AgentRun(
            id=uuid.uuid4(), knowledge_base_id=kb_id, workspace_id=uuid.uuid4(),
            user_id=uuid.uuid4(), input="创建工单", status="awaiting_approval",
            trace_id="trace-admin-queue", result={}, error=None,
            created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
        )
        db = _ExecuteSession([(run, True, None, None, None, 0.0)])

        with patch(
            "app.api.v1.agent_runs.accessible_kb_ids",
            new=AsyncMock(return_value=[kb_id]),
        ):
            await list_agent_runs(
                pending_approval_for=True,
                limit=10,
                offset=0,
                context=_context(SimpleNamespace(id=admin_id, role="admin")),
                db=db,
            )

        sql = str(db.statements[0].compile())
        # 普通任务对 admin 不限发起人；Demo 任务只能由受指派的管理员看到。
        self.assertIn("approvals.status", sql)
        self.assertIn("approvals.approver_id", sql)
        self.assertIn("agent_runs.demo_session_id IS NULL", sql)
        self.assertNotIn("agent_runs.user_id = :", sql)

    async def test_non_admin_pending_approval_queue_filters_by_approver(self) -> None:
        """非 admin 复核者只看到指派给自己的待审批（approver_id == user.id）。"""
        approver_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        run = AgentRun(
            id=uuid.uuid4(), knowledge_base_id=kb_id, workspace_id=uuid.uuid4(),
            user_id=uuid.uuid4(), input="创建工单", status="awaiting_approval",
            trace_id="trace-approver-queue", result={}, error=None,
            created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
        )
        db = _ExecuteSession([(run, True, None, None, None, 0.0)])

        with patch(
            "app.api.v1.agent_runs.accessible_kb_ids",
            new=AsyncMock(return_value=[kb_id]),
        ):
            await list_agent_runs(
                pending_approval_for=True,
                limit=10,
                offset=0,
                context=_context(SimpleNamespace(id=approver_id, role="user")),
                db=db,
            )

        sql = str(db.statements[0].compile())
        self.assertIn("approvals.approver_id = :approver_id_1", sql)

    async def test_history_lists_support_offset_paging(self) -> None:
        workspace_id = uuid.uuid4()
        user = SimpleNamespace(id=uuid.uuid4(), role="user")
        db = _ScalarsSession([])

        with (
            patch("app.api.v1.chat._require_workspace_access", new=AsyncMock()),
            patch("app.api.v1.chat.accessible_kb_ids", new=AsyncMock(return_value=None)),
        ):
            result = await list_workspace_conversations(
                workspace_id, limit=30, offset=60, context=_context(user), db=db,
            )

        self.assertEqual([], result)
        conversation_sql = str(
            db.statements[0].compile(compile_kwargs={"literal_binds": True})
        )
        self.assertIn("LIMIT 30", conversation_sql)
        self.assertIn("OFFSET 60", conversation_sql)

        run_db = _ExecuteSession([])
        with patch(
            "app.api.v1.agent_runs.accessible_kb_ids",
            new=AsyncMock(return_value=None),
        ):
            await list_agent_runs(
                status_filter=None, limit=10, offset=20, context=_context(user), db=run_db
            )
        run_sql = str(
            run_db.statements[0].compile(compile_kwargs={"literal_binds": True})
        )
        self.assertIn("LIMIT 10", run_sql)
        self.assertIn("OFFSET 20", run_sql)

    async def test_conversation_citations_flag_unlinked_versions_of_one_matter(self) -> None:
        """I-07 wrap-up: two served documents that look like versions of one
        rule are flagged on each other; a lapsed one is not."""
        user_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        conversation = Conversation(
            id=uuid.uuid4(), knowledge_base_id=kb_id, workspace_id=uuid.uuid4(),
            user_id=user_id, title="报销", created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        message = Message(
            id=uuid.uuid4(), conversation_id=conversation.id, role="assistant",
            content="三十天或十五天", token_in=1, token_out=2, cost=0,
            latency_ms=10, confidence=0.9, created_at=datetime.now(timezone.utc),
        )
        rows = []
        documents = []
        for filename, until in (
            ("报销制度2025.pdf", None),
            ("报销制度（2026修订）.pdf", None),
            ("报销制度2024.pdf", date(2000, 1, 1)),
        ):
            version_id = uuid.uuid4()
            document = Document(
                id=uuid.uuid4(), knowledge_base_id=kb_id, filename=filename,
                current_version_id=version_id, effective_until=until,
            )
            documents.append(document)
            rows.append((
                Citation(
                    id=uuid.uuid4(), message_id=message.id, chunk_id=uuid.uuid4(),
                    score=0.8, rerank_score=0.9, snippet="天", page=1, heading_path="报销",
                ),
                version_id, document, 1, "page:1", kb_id, "报销知识库", 1,
            ))
        db = _ConversationSession(conversation, [message], rows)

        with patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()):
            result = await get_conversation(
                conversation.id,
                context=_context(SimpleNamespace(id=user_id, role="user")),
                db=db,
            )

        flags = [item.possible_conflict_document_ids for item in result.messages[0].citations]
        self.assertEqual([[documents[1].id], [documents[0].id], []], flags)

    async def test_conversation_citations_include_authoritative_document_source(self) -> None:
        user_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        conversation = Conversation(
            id=uuid.uuid4(), knowledge_base_id=kb_id, workspace_id=uuid.uuid4(),
            user_id=user_id, title="报销", created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        message = Message(
            id=uuid.uuid4(), conversation_id=conversation.id, role="assistant",
            content="七个工作日", token_in=1, token_out=2, cost=0,
            latency_ms=10, confidence=0.9, created_at=datetime.now(timezone.utc),
        )
        document_id = uuid.uuid4()
        cited_version_id = uuid.uuid4()
        document = Document(
            id=document_id, knowledge_base_id=kb_id, filename="员工报销制度.pdf",
            current_version_id=uuid.uuid4(), effective_until=date(2000, 1, 1),
        )
        citation = Citation(
            id=uuid.uuid4(), message_id=message.id, chunk_id=uuid.uuid4(),
            score=0.8, rerank_score=0.9, snippet="七个工作日", page=3,
            heading_path="财务 > 报销",
        )
        db = _ConversationSession(
            conversation,
            [message],
            [(
                citation,
                cited_version_id,
                document,
                2,
                "page:3",
                kb_id,
                "报销知识库",
                2,
            )],
        )
        db.current_version_rows = [(document_id, 3)]

        with patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()):
            result = await get_conversation(
                conversation.id,
                context=_context(SimpleNamespace(id=user_id, role="user")),
                db=db,
            )

        source = result.messages[0].citations[0]
        self.assertEqual(document_id, source.document_id)
        self.assertEqual("员工报销制度.pdf", source.filename)
        self.assertEqual(2, source.version_no)
        # U-02 / I-07: the document moved on and its rule has lapsed.
        self.assertEqual("outdated", source.version_status)
        self.assertEqual(3, source.current_version_no)
        self.assertEqual("expired", source.applicability.status)
        self.assertEqual("page:3", source.source_ref)
        self.assertEqual(kb_id, source.knowledge_base_id)
        citation_sql = next(
            str(statement) for statement in db.statements if "FROM citations" in str(statement)
        )
        self.assertIn("chunks.knowledge_base_id", citation_sql)
        self.assertIn("document_versions.document_id = documents.id", citation_sql)

    async def test_conversation_keeps_snapshot_when_source_chunk_was_replaced(self) -> None:
        user_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        document_id = uuid.uuid4()
        conversation = Conversation(
            id=uuid.uuid4(), knowledge_base_id=kb_id, workspace_id=uuid.uuid4(),
            user_id=user_id, title="历史引用", created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        message = Message(
            id=uuid.uuid4(), conversation_id=conversation.id, role="assistant",
            content="历史答案 [1]", token_in=1, token_out=2, cost=0,
            latency_ms=10, confidence=0.9, created_at=datetime.now(timezone.utc),
        )
        citation = Citation(
            id=uuid.uuid4(), message_id=message.id, chunk_id=None,
            score=0.8, rerank_score=0.9, snippet="已保存的原文片段", page=0,
            heading_path="网络 > VPN", source_document_id=document_id,
            source_document_version_id=uuid.uuid4(), source_filename="VPN.md",
            source_version_no=4, source_ref="网络 > VPN",
            source_knowledge_base_id=kb_id, source_knowledge_base_name="IT 知识库",
            source_chunk_seq=7,
        )
        db = _ConversationSession(
            conversation,
            [message],
            [(citation, None, None, None, None, None, None, None)],
        )

        with patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()):
            result = await get_conversation(
                conversation.id,
                context=_context(SimpleNamespace(id=user_id, role="user")),
                db=db,
            )

        source = result.messages[0].citations[0]
        self.assertFalse(source.source_available)
        self.assertIsNone(source.chunk_id)
        self.assertEqual(document_id, source.document_id)
        self.assertEqual("VPN.md", source.filename)
        self.assertEqual("网络 > VPN", source.source_ref)
        self.assertEqual(7, source.chunk_seq)
        self.assertEqual("deleted", source.version_status)
        self.assertIsNone(source.applicability)

    def test_document_output_includes_updated_at(self) -> None:
        now = datetime.now(timezone.utc)
        document = Document(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="制度.pdf",
            mime_type="application/pdf", status="indexed", current_version_id=uuid.uuid4(),
            created_at=now, updated_at=now,
        )

        result = DocumentOut.model_validate(document)

        self.assertEqual(now, result.updated_at)

    async def test_parse_preview_uses_requested_chunks_historical_version(self) -> None:
        now = datetime.now(timezone.utc)
        document_id = uuid.uuid4()
        current_version_id = uuid.uuid4()
        historical_version_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        document = Document(
            id=document_id, knowledge_base_id=kb_id, filename="制度.pdf",
            mime_type="application/pdf", status="indexed", current_version_id=current_version_id,
            created_at=now, updated_at=now,
        )
        version = DocumentVersion(
            id=historical_version_id, document_id=document_id, version_no=1, file_path="制度.pdf",
            is_current=False, created_at=now, updated_at=now,
        )
        chunks = [
            Chunk(
                id=uuid.uuid4(), document_id=document_id,
                document_version_id=historical_version_id, knowledge_base_id=kb_id,
                seq=index, content=f"片段 {index}", created_at=now, updated_at=now,
            )
            for index in range(51)
        ]
        db = AsyncMock()
        db.get = AsyncMock(side_effect=[document, chunks[-1], version])
        db.scalars = AsyncMock(side_effect=[chunks, []])

        with patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()):
            result = await parse_preview(
                document_id,
                chunk_id=chunks[-1].id,
                user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                db=db,
            )

        # I-04: a chunk after the first 50 is located by paging to the page
        # that contains it instead of being appended to a fixed excerpt.
        self.assertEqual(1, len(result.blocks))
        self.assertEqual(chunks[-1].id, result.blocks[0].chunk_id)
        self.assertEqual(50, result.offset)
        self.assertEqual(51, result.chunk_count)
        self.assertFalse(result.has_more)
        self.assertEqual("片段 50", result.blocks[0].content)
        self.assertEqual(historical_version_id, result.document_version_id)

    async def test_parse_preview_of_non_current_version_requires_owner(self) -> None:
        now = datetime.now(timezone.utc)
        document_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        document = Document(
            id=document_id, knowledge_base_id=kb_id, filename="制度.pdf",
            mime_type="application/pdf", status="indexed", current_version_id=uuid.uuid4(),
            created_at=now, updated_at=now,
        )
        # 历史版本：is_current=False 且 index_status != "candidate"。
        version = DocumentVersion(
            id=uuid.uuid4(), document_id=document_id, version_no=1, file_path="制度.pdf",
            is_current=False, index_status="stale", created_at=now, updated_at=now,
        )
        chunks = [
            Chunk(
                id=uuid.uuid4(), document_id=document_id,
                document_version_id=version.id, knowledge_base_id=kb_id,
                seq=1, content="片段", created_at=now, updated_at=now,
            )
        ]
        db = AsyncMock()
        db.get = AsyncMock(side_effect=[document, chunks[0], version])
        db.scalars = AsyncMock(side_effect=[chunks, []])
        permission = AsyncMock()

        with patch("app.api.v1.documents.require_kb_permission", new=permission):
            await parse_preview(
                document_id,
                chunk_id=chunks[0].id,
                user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                db=db,
            )

        # finding-15: read/write 用户预览非 current/candidate 版本被要求 owner 权限。
        self.assertEqual(("owner",), permission.await_args.kwargs["levels"])

    async def test_parse_preview_rejects_chunk_from_another_document(self) -> None:
        now = datetime.now(timezone.utc)
        document = Document(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="制度.pdf",
            mime_type="application/pdf", status="indexed", current_version_id=uuid.uuid4(),
            created_at=now, updated_at=now,
        )
        foreign_chunk = Chunk(
            id=uuid.uuid4(), document_id=uuid.uuid4(),
            document_version_id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(),
            seq=1, content="其他文档片段", created_at=now, updated_at=now,
        )
        db = AsyncMock()
        db.get = AsyncMock(side_effect=[document, foreign_chunk])

        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            self.assertRaises(HTTPException) as raised,
        ):
            await parse_preview(
                document.id,
                chunk_id=foreign_chunk.id,
                user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                db=db,
            )

        self.assertEqual(404, raised.exception.status_code)
        self.assertEqual("Document chunk not found", raised.exception.detail)


if __name__ == "__main__":
    unittest.main()
