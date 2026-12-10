from pathlib import Path
import unittest


class Migration0038Test(unittest.TestCase):
    def test_feedback_issue_report_migration_follows_0037(self):
        path = (
            Path(__file__).parents[1]
            / "alembic"
            / "versions"
            / "20260919_0038_feedback_issue_reports.py"
        )
        source = path.read_text(encoding="utf-8")
        self.assertIn('revision: str = "20260919_0038"', source)
        self.assertIn('down_revision: str | None = "20260810_0037"', source)
        self.assertIn('"kind"', source)
        self.assertIn('server_default="answer_rating"', source)
        self.assertIn('"reason"', source)
        self.assertIn('op.alter_column("feedbacks", "rating", existing_type=sa.String(), nullable=True)', source)

    def test_no_other_migration_shares_the_head(self):
        versions = Path(__file__).parents[1] / "alembic" / "versions"
        heads = [
            path.name
            for path in versions.glob("*.py")
            if 'down_revision: str | None = "20260810_0037"' in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(["20260919_0038_feedback_issue_reports.py"], heads)
