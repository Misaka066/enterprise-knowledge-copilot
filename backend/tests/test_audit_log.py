import unittest
import uuid
from datetime import datetime
from types import SimpleNamespace

from app.api.v1.audit import list_audit_logs
from app.models.audit import AuditLog
from app.services.audit_service import record_audit_log


class AuditSession:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.added = []
        self.commits = 0

    async def scalars(self, statement):
        return self.rows

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1


class AuditLogTest(unittest.IsolatedAsyncioTestCase):
    async def test_record_audit_log_persists_action_metadata(self) -> None:
        db = AuditSession()
        actor_id = uuid.uuid4()

        log = await record_audit_log(
            db,
            actor_id=actor_id,
            action="settings.update",
            resource_type="settings",
            resource_id=None,
            metadata={"changed": ["llm_model"]},
        )

        self.assertIsInstance(log, AuditLog)
        self.assertEqual(actor_id, log.actor_id)
        self.assertEqual("settings.update", log.action)
        self.assertEqual("settings", log.resource_type)
        self.assertEqual({"changed": ["llm_model"]}, log.details)
        self.assertEqual([log], db.added)
        self.assertEqual(1, db.commits)

    async def test_record_audit_log_can_skip_commit(self) -> None:
        db = AuditSession()

        log = await record_audit_log(
            db,
            actor_id=uuid.uuid4(),
            action="settings.update",
            resource_type="settings",
            metadata={"changed": []},
            commit=False,
        )

        self.assertEqual([log], db.added)
        self.assertEqual(0, db.commits)

    async def test_admin_can_list_audit_logs(self) -> None:
        log = AuditLog(
            id=uuid.uuid4(),
            actor_id=uuid.uuid4(),
            action="auth.login",
            resource_type="user",
            resource_id=uuid.uuid4(),
            details={"status": "success"},
            created_at=datetime.now(),
        )
        db = AuditSession([log])

        rows = await list_audit_logs(user=SimpleNamespace(role="admin"), db=db)

        self.assertEqual(1, len(rows))
        self.assertEqual("auth.login", rows[0].action)
        self.assertEqual({"status": "success"}, rows[0].details)


if __name__ == "__main__":
    unittest.main()
