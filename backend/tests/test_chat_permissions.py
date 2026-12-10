import unittest
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.api.v1.chat import get_conversation, list_conversations
from app.deps import AuthContext
from app.models.conversation import Conversation
from app.services.chat_service import get_or_create_conversation


def _user(user_id: uuid.UUID, role: str = "user") -> SimpleNamespace:
    return SimpleNamespace(id=user_id, role=role)


def _context(user: SimpleNamespace) -> AuthContext:
    return AuthContext(user=user, demo_session_id=None, expires_at=datetime.max)


def _conversation(kb_id: uuid.UUID, user_id: uuid.UUID) -> Conversation:
    now = datetime.now()
    return Conversation(
        id=uuid.uuid4(),
        knowledge_base_id=kb_id,
        workspace_id=uuid.uuid4(),
        user_id=user_id,
        title="会话",
        created_at=now,
        updated_at=now,
    )


class QueryCaptureSession:
    def __init__(self, rows: list[Conversation] | None = None):
        self.rows = rows or []
        self.statements = []

    async def scalars(self, statement):
        self.statements.append(statement)
        return self.rows


class ConversationGetSession:
    def __init__(self, conversation: Conversation):
        self.conversation = conversation

    async def get(self, model, object_id):
        if model is Conversation and object_id == self.conversation.id:
            return self.conversation
        return None

    async def scalars(self, statement):
        sql = str(statement)
        if "conversation_knowledge_bases" in sql:
            return [self.conversation.knowledge_base_id]
        if "knowledge_bases.id" in sql:
            return [self.conversation.knowledge_base_id]
        return []

    async def execute(self, statement):
        class Rows:
            def all(inner_self):
                if "conversation_knowledge_bases" in str(statement):
                    return [(
                        self.conversation.id,
                        self.conversation.knowledge_base_id,
                        "知识库",
                    )]
                return []

        return Rows()


class ChatPermissionTest(unittest.IsolatedAsyncioTestCase):
    async def test_non_admin_lists_only_own_conversations(self) -> None:
        kb_id = uuid.uuid4()
        user = _user(uuid.uuid4())
        db = QueryCaptureSession()

        with patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()):
            await list_conversations(kb_id, context=_context(user), db=db)

        self.assertEqual(1, len(db.statements))
        sql = str(db.statements[0])
        self.assertIn("conversations.knowledge_base_id", sql)
        self.assertIn("AND conversations.user_id", sql)

    async def test_admin_lists_all_kb_conversations(self) -> None:
        kb_id = uuid.uuid4()
        admin = _user(uuid.uuid4(), role="admin")
        db = QueryCaptureSession()

        with patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()):
            await list_conversations(kb_id, context=_context(admin), db=db)

        sql = str(db.statements[0])
        self.assertIn("conversations.knowledge_base_id", sql)
        self.assertNotIn("AND conversations.user_id", sql)

    async def test_non_admin_cannot_read_other_users_conversation(self) -> None:
        conversation = _conversation(uuid.uuid4(), user_id=uuid.uuid4())
        user = _user(uuid.uuid4())
        db = ConversationGetSession(conversation)

        with patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()):
            with self.assertRaises(HTTPException) as exc:
                await get_conversation(conversation.id, context=_context(user), db=db)

        self.assertEqual(404, exc.exception.status_code)

    async def test_admin_can_read_other_users_conversation(self) -> None:
        conversation = _conversation(uuid.uuid4(), user_id=uuid.uuid4())
        admin = _user(uuid.uuid4(), role="admin")
        db = ConversationGetSession(conversation)

        with patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()):
            result = await get_conversation(conversation.id, context=_context(admin), db=db)

        self.assertEqual(conversation.id, result.id)

    async def test_non_admin_cannot_continue_other_users_conversation(self) -> None:
        kb_id = uuid.uuid4()
        conversation = _conversation(kb_id, user_id=uuid.uuid4())
        user = _user(uuid.uuid4())
        db = ConversationGetSession(conversation)

        with self.assertRaises(HTTPException) as exc:
            await get_or_create_conversation(
                db,
                workspace_id=conversation.workspace_id,
                kb_ids=[kb_id],
                user=user,
                conversation_id=conversation.id,
                question="继续提问",
            )

        self.assertEqual(404, exc.exception.status_code)

    async def test_admin_can_continue_other_users_conversation(self) -> None:
        kb_id = uuid.uuid4()
        conversation = _conversation(kb_id, user_id=uuid.uuid4())
        admin = _user(uuid.uuid4(), role="admin")
        db = ConversationGetSession(conversation)

        result = await get_or_create_conversation(
            db,
            workspace_id=conversation.workspace_id,
            kb_ids=[kb_id],
            user=admin,
            conversation_id=conversation.id,
            question="继续提问",
        )

        self.assertEqual(conversation.id, result.id)


if __name__ == "__main__":
    unittest.main()
