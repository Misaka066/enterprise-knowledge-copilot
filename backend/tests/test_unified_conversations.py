import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.chat import _resolve_new_scope
from app.models.conversation import Conversation, ConversationKnowledgeBase
from app.models.workspace import Workspace
from app.schemas.chat import ChatRequest
from app.services.chat_service import (
    get_or_create_conversation,
    require_conversation_access,
)


class CreateSession:
    def __init__(self):
        self.added = []

    def add(self, value):
        if getattr(value, "id", None) is None:
            value.id = uuid.uuid4()
        now = datetime.now()
        if getattr(value, "created_at", None) is None:
            value.created_at = now
        if getattr(value, "updated_at", None) is None:
            value.updated_at = now
        self.added.append(value)

    def add_all(self, values):
        self.added.extend(values)

    async def flush(self):
        return None


class AccessSession:
    def __init__(self, conversation: Conversation, existing_ids: list[uuid.UUID]):
        self.conversation = conversation
        self.existing_ids = existing_ids

    async def scalars(self, statement):
        sql = str(statement)
        if "conversation_knowledge_bases" in sql:
            return self.existing_ids
        if "knowledge_bases.id" in sql:
            return self.existing_ids
        return []


class ScopeSession:
    def __init__(self, workspace_id: uuid.UUID, available: list[uuid.UUID]):
        self.workspace = Workspace(
            id=workspace_id,
            name="研发",
            owner_id=uuid.uuid4(),
            workspace_type="team",
        )
        self.available = available

    async def get(self, model, object_id):
        if model is Workspace and object_id == self.workspace.id:
            return self.workspace
        return None

    async def scalars(self, statement):
        return self.available


class UnifiedConversationTest(unittest.IsolatedAsyncioTestCase):
    def test_existing_conversation_cannot_receive_a_new_scope(self) -> None:
        with self.assertRaises(ValidationError):
            ChatRequest(
                conversation_id=uuid.uuid4(),
                question="继续",
                knowledge_base_ids=[uuid.uuid4()],
            )

    async def test_new_conversation_freezes_all_selected_knowledge_bases(self) -> None:
        workspace_id = uuid.uuid4()
        kb_ids = [uuid.uuid4(), uuid.uuid4()]
        user = SimpleNamespace(id=uuid.uuid4(), role="user")
        db = CreateSession()

        conversation = await get_or_create_conversation(
            db,
            workspace_id=workspace_id,
            kb_ids=kb_ids,
            user=user,
            conversation_id=None,
            question="差旅和采购分别如何审批？",
        )

        self.assertEqual(workspace_id, conversation.workspace_id)
        self.assertIsNone(conversation.knowledge_base_id)
        scopes = [
            item.knowledge_base_id
            for item in db.added
            if isinstance(item, ConversationKnowledgeBase)
        ]
        self.assertEqual(kb_ids, scopes)

    async def test_revoked_scope_blocks_the_whole_conversation(self) -> None:
        workspace_id = uuid.uuid4()
        kb_ids = [uuid.uuid4(), uuid.uuid4()]
        user = SimpleNamespace(id=uuid.uuid4(), role="user")
        conversation = Conversation(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            knowledge_base_id=None,
            user_id=user.id,
            title="跨库问答",
        )
        db = AccessSession(conversation, kb_ids)

        with patch(
            "app.services.chat_service.accessible_kb_ids",
            new=AsyncMock(return_value=[kb_ids[0]]),
        ):
            with self.assertRaises(HTTPException) as raised:
                await require_conversation_access(db, conversation, user)

        self.assertEqual(403, raised.exception.status_code)
        self.assertEqual(
            "conversation_scope_access_changed", raised.exception.detail["code"]
        )

    async def test_explicit_scope_rejects_an_unavailable_knowledge_base(self) -> None:
        workspace_id = uuid.uuid4()
        available = uuid.uuid4()
        unavailable = uuid.uuid4()
        db = ScopeSession(workspace_id, [available])

        with self.assertRaises(HTTPException) as raised:
            await _resolve_new_scope(
                workspace_id,
                [available, unavailable],
                SimpleNamespace(id=uuid.uuid4(), role="admin"),
                db,
            )

        self.assertEqual(403, raised.exception.status_code)
        self.assertEqual("knowledge_base_access_denied", raised.exception.detail["code"])

    async def test_demo_conversation_requires_exact_live_sid_even_for_admin(self) -> None:
        owner_id = uuid.uuid4()
        conversation = Conversation(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            user_id=owner_id,
            demo_session_id=str(uuid.uuid4()),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            title="VPN 演示",
        )

        with self.assertRaises(HTTPException) as raised:
            await require_conversation_access(
                SimpleNamespace(),
                conversation,
                SimpleNamespace(id=owner_id, role="admin", is_demo=False),
            )

        self.assertEqual(404, raised.exception.status_code)

    async def test_demo_conversation_rejects_expired_or_wrong_session(self) -> None:
        owner_id = uuid.uuid4()
        live_conversation = Conversation(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            user_id=owner_id,
            demo_session_id=str(uuid.uuid4()),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            title="VPN 演示",
        )
        expired_conversation = Conversation(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            user_id=owner_id,
            demo_session_id=str(uuid.uuid4()),
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            title="过期演示",
        )
        user = SimpleNamespace(id=owner_id, role="user", is_demo=True)

        for conversation, sid in (
            (live_conversation, str(uuid.uuid4())),
            (expired_conversation, expired_conversation.demo_session_id),
        ):
            with self.subTest(conversation_id=conversation.id):
                with self.assertRaises(HTTPException) as raised:
                    await require_conversation_access(
                        SimpleNamespace(),
                        conversation,
                        user,
                        demo_session_id=sid,
                    )
                self.assertEqual(404, raised.exception.status_code)

    async def test_demo_conversation_accepts_matching_live_sid(self) -> None:
        owner_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        sid = str(uuid.uuid4())
        conversation = Conversation(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            user_id=owner_id,
            demo_session_id=sid,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            title="VPN 演示",
        )
        user = SimpleNamespace(id=owner_id, role="user", is_demo=True)

        with patch(
            "app.services.chat_service.accessible_kb_ids",
            new=AsyncMock(return_value=[kb_id]),
        ):
            scope = await require_conversation_access(
                AccessSession(conversation, [kb_id]),
                conversation,
                user,
                demo_session_id=sid,
            )

        self.assertEqual([kb_id], scope)


if __name__ == "__main__":
    unittest.main()
