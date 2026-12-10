"""Per-question scoring rubric for evaluation questions.

Revision ID: 20260925_0048
Revises: 20260924_0047

An imported suite may give each question scoring rules apart from its
reference answer: required, optional and forbidden points. The answer
correctness judge decides on those rules; the reference answer only shows
what a good answer looks like. Questions without a rubric (older suites and
ad-hoc questions) keep NULL and are judged against the reference alone.
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20260925_0048"
down_revision: str | None = "20260924_0047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "eval_questions",
        sa.Column("scoring_rubric", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("eval_questions", "scoring_rubric")
