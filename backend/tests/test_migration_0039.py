from pathlib import Path
import unittest


class Migration0039Test(unittest.TestCase):
    def test_publish_governance_migration_follows_0038(self):
        path = (
            Path(__file__).parents[1]
            / "alembic"
            / "versions"
            / "20260921_0039_knowledge_publish_governance.py"
        )
        source = path.read_text(encoding="utf-8")
        self.assertIn('revision: str = "20260921_0039"', source)
        self.assertIn('down_revision: str | None = "20260919_0038"', source)
        self.assertIn('"publish_policy"', source)
        self.assertIn('server_default="auto"', source)
        self.assertIn('"publish_status"', source)
        self.assertIn('server_default="not_required"', source)
        self.assertIn('"processing_options"', source)
        # Versions already serving users must not appear as "never accepted".
        self.assertIn("SET publish_status = 'published'", source)
        self.assertIn("WHERE is_current", source)

    def test_no_other_migration_shares_the_head(self):
        versions = Path(__file__).parents[1] / "alembic" / "versions"
        heads = [
            path.name
            for path in versions.glob("*.py")
            if 'down_revision: str | None = "20260919_0038"' in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(["20260921_0039_knowledge_publish_governance.py"], heads)

    def test_orm_defaults_match_migration_defaults(self):
        from app.models.document import DocumentVersion
        from app.models.knowledge_base import KnowledgeBase

        self.assertEqual("auto", KnowledgeBase.__table__.c.publish_policy.default.arg)
        self.assertEqual("not_required", DocumentVersion.__table__.c.publish_status.default.arg)
        self.assertTrue(DocumentVersion.__table__.c.published_by_id.nullable)
