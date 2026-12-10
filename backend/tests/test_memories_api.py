import unittest
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.api.v1.memories import (
    clear_private_memories,
    delete_memory,
    list_memories,
    reject_memory,
)
from app.deps import AuthContext
from app.models.memory import Memory, MemorySuppression


class MemoryApiSession:
    def __init__(self, *, memory: Memory | None = None, rowcount: int = 0) -> None:
        self.memory = memory
        self.rowcount = rowcount
        self.statements: list[object] = []
        self.added: list[object] = []
        self.deleted: list[object] = []
        self.commits = 0

    async def get(self, model, object_id):
        return self.memory

    async def scalar(self, statement):
        self.statements.append(statement)
        return None

    async def scalars(self, statement):
        self.statements.append(statement)
        return []

    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(rowcount=self.rowcount)

    def add(self, item: object) -> None:
        self.added.append(item)

    async def delete(self, item: object) -> None:
        self.deleted.append(item)

    async def commit(self) -> None:
        self.commits += 1


def private_memory(owner_id: uuid.UUID, *, status: str = "active") -> Memory:
    return Memory(
        id=uuid.uuid4(),
        scope="global_private",
        owner_id=owner_id,
        workspace_id=None,
        memory_type="preference",
        memory_key="response_style",
        value="始终使用简洁中文",
        confidence=1.0,
        status=status,
        metadata_json={},
    )


def _context(user: SimpleNamespace) -> AuthContext:
    return AuthContext(user=user, demo_session_id=None, expires_at=datetime.max)


class MemoryApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_default_list_only_selects_active_memories(self) -> None:
        user = SimpleNamespace(id=uuid.uuid4(), role="user")
        db = MemoryApiSession()

        self.assertEqual([], await list_memories(context=_context(user), db=db))

        statement = db.statements[0]
        self.assertIn("memories.status", str(statement))
        self.assertIn("active", statement.compile().params.values())

    async def test_individual_delete_physically_removes_memory(self) -> None:
        user = SimpleNamespace(id=uuid.uuid4(), role="user")
        memory = private_memory(user.id)
        db = MemoryApiSession(memory=memory)

        with patch(
            "app.api.v1.memories.record_audit_log", new=AsyncMock()
        ) as audit:
            await delete_memory(memory.id, context=_context(user), db=db)

        self.assertEqual([memory], db.deleted)
        self.assertEqual(1, db.commits)
        self.assertEqual({"scope": "global_private"}, audit.await_args.kwargs["metadata"])

    async def test_reject_erases_value_and_keeps_only_suppression_fingerprint(self) -> None:
        user = SimpleNamespace(id=uuid.uuid4(), role="user")
        memory = private_memory(user.id)
        original_value = memory.value
        db = MemoryApiSession(memory=memory)

        with patch("app.api.v1.memories.record_audit_log", new=AsyncMock()):
            rejected = await reject_memory(memory.id, context=_context(user), db=db)

        suppression = next(item for item in db.added if isinstance(item, MemorySuppression))
        self.assertEqual("", rejected.value)
        self.assertEqual("rejected", rejected.status)
        self.assertNotIn(original_value, suppression.fingerprint)
        self.assertEqual(64, len(suppression.fingerprint))
        self.assertEqual(1, db.commits)

    async def test_bulk_clear_deletes_all_statuses_and_audits_count(self) -> None:
        user = SimpleNamespace(id=uuid.uuid4(), role="user")
        db = MemoryApiSession(rowcount=3)

        with patch(
            "app.api.v1.memories.record_audit_log", new=AsyncMock()
        ) as audit:
            await clear_private_memories(scope="global_private", context=_context(user), db=db)

        statement = db.statements[0]
        self.assertNotIn("memories.status", str(statement))
        self.assertEqual(
            {"scope": "global_private", "deleted_count": 3},
            audit.await_args.kwargs["metadata"],
        )
        self.assertEqual(1, db.commits)

    async def test_repeated_bulk_clear_is_idempotent(self) -> None:
        user = SimpleNamespace(id=uuid.uuid4(), role="user")
        db = MemoryApiSession(rowcount=0)

        with patch(
            "app.api.v1.memories.record_audit_log", new=AsyncMock()
        ) as audit:
            await clear_private_memories(scope="global_private", context=_context(user), db=db)

        self.assertEqual(0, audit.await_args.kwargs["metadata"]["deleted_count"])
        self.assertEqual(1, db.commits)


if __name__ == "__main__":
    unittest.main()
