"""Add logical provider-call request fingerprints.

Revision ID: 20260724_0033
Revises: 20260723_0032
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "20260724_0033"
down_revision: str | None = "20260723_0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "model_cost_entries",
        sa.Column("request_fingerprint", sa.String(length=64), nullable=True),
    )
    op.create_check_constraint(
        "ck_model_cost_entries_request_fingerprint_length",
        "model_cost_entries",
        "request_fingerprint IS NULL OR char_length(request_fingerprint) = 64",
    )


def downgrade() -> None:
    raise RuntimeError("20260724_0033 is forward-only for provider ledger integrity")
