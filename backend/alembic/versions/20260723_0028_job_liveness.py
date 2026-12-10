"""Persist monotonic job progress and liveness.

Revision ID: 20260723_0028
Revises: 20260723_0027
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "20260723_0028"
down_revision: str | None = "20260723_0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ingest_jobs",
        sa.Column("progress_seq", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "ingest_jobs",
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "ingest_jobs",
        sa.Column("retryable", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    raise RuntimeError(
        "20260723_0028 is forward-only because dropping job liveness loses recovery state"
    )
