"""Minimal structured trace per answered turn (G-11).

Revision ID: 20260924_0044
Revises: 20260923_0043

A reported answer could only be explained from the answer text and its
citations: what the question was rewritten to, which chunks each retrieval
path returned, which were packed or dropped, and how each claim was judged
were gone after the turn. ``message_traces`` keeps that record for one
assistant message, as ids, ranks, scores and hashes only. It holds no chunk
or answer text; the rewritten question and subqueries are redacted before
they are written. Rows expire after the retention period (D-11), except
while a feedback case about the message is open or recently closed.
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260924_0044"
down_revision: str | None = "20260923_0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "message_traces",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "message_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("trace_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("trace", postgresql.JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("message_id", name="uq_message_traces_message_id"),
    )
    op.create_index("ix_message_traces_expires_at", "message_traces", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_message_traces_expires_at", table_name="message_traces")
    op.drop_table("message_traces")
