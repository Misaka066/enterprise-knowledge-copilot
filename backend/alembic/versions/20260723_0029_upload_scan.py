"""Persist upload scan state before ingestion.

Revision ID: 20260723_0029
Revises: 20260723_0028
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "20260723_0029"
down_revision: str | None = "20260723_0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "document_versions",
        sa.Column("scan_status", sa.String(), server_default="pending", nullable=False),
    )
    op.add_column("document_versions", sa.Column("scan_error", sa.Text(), nullable=True))
    op.add_column(
        "document_versions",
        sa.Column("scanned_at", sa.DateTime(timezone=True), nullable=True),
    )
    # Existing versions were already accepted and parsed by previous releases.
    op.execute(
        "UPDATE document_versions SET scan_status = 'clean', scanned_at = created_at"
    )


def downgrade() -> None:
    raise RuntimeError(
        "20260723_0029 is forward-only because removing scan state can bypass ingestion gates"
    )
