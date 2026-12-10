from pathlib import Path
import unittest
import unittest.mock

VERSIONS = Path(__file__).parents[1] / "alembic" / "versions"


class Migration0040Test(unittest.TestCase):
    def test_feedback_cases_migration_follows_0039(self):
        source = (VERSIONS / "20260922_0040_feedback_cases.py").read_text(encoding="utf-8")
        self.assertIn('revision: str = "20260922_0040"', source)
        self.assertIn('down_revision: str | None = "20260921_0039"', source)
        self.assertIn('"feedback_cases"', source)
        # The case must outlive the conversation, the feedback row and the
        # knowledge base; only its workspace may take it down.
        for column in ("feedback_id", "conversation_id", "message_id", "knowledge_base_id", "reporter_id"):
            self.assertIn(f'"{column}"', source)
        self.assertEqual(1, source.count('ondelete="CASCADE"'))
        self.assertIn('sa.ForeignKey("workspaces.id", ondelete="CASCADE")', source)
        self.assertIn('server_default="open"', source)
        self.assertIn('server_default="not_run"', source)
        self.assertIn('"user_visible_reply"', source)
        self.assertIn("uq_feedback_cases_feedback_id", source)

    def test_orm_matches_migration_defaults(self):
        from app.models.feedback import FeedbackCase

        table = FeedbackCase.__table__
        self.assertEqual("open", table.c.status.default.arg)
        self.assertEqual("not_run", table.c.regression_status.default.arg)
        self.assertEqual("SET NULL", next(iter(table.c.feedback_id.foreign_keys)).ondelete)
        self.assertEqual("CASCADE", next(iter(table.c.workspace_id.foreign_keys)).ondelete)
        self.assertTrue(table.c.reporter_id.nullable)


class Migration0041Test(unittest.TestCase):
    def test_casefold_migration_follows_0040_and_skips_collisions(self):
        source = (VERSIONS / "20260922_0041_casefold_user_emails.py").read_text(encoding="utf-8")
        self.assertIn('revision: str = "20260922_0041"', source)
        self.assertIn('down_revision: str | None = "20260922_0040"', source)
        self.assertIn(".casefold()", source)
        self.assertIn("if folded in taken:", source)
        self.assertIn("ORDER BY created_at, id", source)
        self.assertIn("UPDATE users SET email = :email WHERE id = :id", source)

    def test_no_other_migration_shares_the_heads(self):
        for parent, child in (
            ("20260921_0039", "20260922_0040_feedback_cases.py"),
            ("20260922_0040", "20260922_0041_casefold_user_emails.py"),
        ):
            heads = [
                path.name
                for path in VERSIONS.glob("*.py")
                if f'down_revision: str | None = "{parent}"' in path.read_text(encoding="utf-8")
            ]
            self.assertEqual([child], heads)

    def test_casefold_upgrade_folds_and_skips(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "migration_0041", VERSIONS / "20260922_0041_casefold_user_emails.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        rows = [
            ("id-1", "Alice@Example.com"),
            ("id-2", "bob@example.com"),
            ("id-3", "Bob@Example.com"),  # folds onto id-2: must be skipped
        ]
        executed: list[tuple[str, dict | None]] = []

        class Result:
            def all(self):
                return rows

        class Bind:
            def execute(self, statement, params=None):
                executed.append((str(statement), params))
                return Result()

        with unittest.mock.patch.object(module.op, "get_bind", return_value=Bind()):
            module.upgrade()

        updates = [params for sql, params in executed if sql.startswith("UPDATE")]
        self.assertEqual([{"email": "alice@example.com", "id": "id-1"}], updates)
