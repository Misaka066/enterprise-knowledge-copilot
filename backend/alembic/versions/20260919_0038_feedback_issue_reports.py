"""Separate answer ratings from unresolved-issue reports in feedback.

Revision ID: 20260919_0038
Revises: 20260810_0037

O-01: refusals, partial coverage and system failures could not be reported
because ``rating`` only described delivered answers. ``kind`` splits the two
populations so helpful_rate keeps its denominator, ``reason`` carries the
structured report code, and ``rating`` becomes NULL for issue reports.
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "20260919_0038"
down_revision: str | None = "20260810_0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "feedbacks",
        sa.Column(
            "kind",
            sa.String(length=24),
            nullable=False,
            server_default="answer_rating",
        ),
    )
    op.add_column(
        "feedbacks",
        sa.Column("reason", sa.String(length=64), nullable=False, server_default=""),
    )
    op.alter_column("feedbacks", "rating", existing_type=sa.String(), nullable=True)
    op.create_index("ix_feedbacks_kind", "feedbacks", ["kind"])


def downgrade() -> None:
    op.drop_index("ix_feedbacks_kind", table_name="feedbacks")
    # Issue reports have no rating; they cannot be represented by the old
    # schema and are removed instead of being disguised as ratings.
    op.execute("DELETE FROM feedbacks WHERE kind <> 'answer_rating' OR rating IS NULL")
    op.alter_column("feedbacks", "rating", existing_type=sa.String(), nullable=False)
    op.drop_column("feedbacks", "reason")
    op.drop_column("feedbacks", "kind")
