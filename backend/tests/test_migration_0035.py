from pathlib import Path
import unittest


class Migration0035Test(unittest.TestCase):
    def test_governance_migration_is_forward_only_and_follows_0034(self):
        path = (
            Path(__file__).parents[1]
            / "alembic"
            / "versions"
            / "20260727_0035_ingestion_quality_governance.py"
        )
        source = path.read_text(encoding="utf-8")
        self.assertIn('revision: str = "20260727_0035"', source)
        self.assertIn('down_revision: str | None = "20260724_0034"', source)
        self.assertIn("document_fingerprints", source)
        self.assertIn("uq_ingest_jobs_active_document_version", source)
        self.assertIn("forward-only", source)
