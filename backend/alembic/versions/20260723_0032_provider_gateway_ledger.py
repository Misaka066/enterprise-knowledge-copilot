"""Add provider gateway identities to the model cost ledger.

Revision ID: 20260723_0032
Revises: 20260723_0031
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "20260723_0032"
down_revision: str | None = "20260723_0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "model_cost_entries",
        sa.Column("provider_call_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "model_cost_entries",
        sa.Column("reservation_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "model_cost_entries",
        sa.Column("request_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "model_cost_entries",
        sa.Column("idempotency_key", sa.String(length=255), nullable=True),
    )
    op.create_unique_constraint(
        "uq_model_cost_entries_provider_call_id",
        "model_cost_entries",
        ["provider_call_id"],
    )
    op.create_unique_constraint(
        "uq_model_cost_entries_reservation_id",
        "model_cost_entries",
        ["reservation_id"],
    )
    op.create_index(
        "ix_model_cost_entries_request_id",
        "model_cost_entries",
        ["request_id"],
    )
    op.create_index(
        "ix_model_cost_entries_idempotency_key",
        "model_cost_entries",
        ["idempotency_key"],
    )


def downgrade() -> None:
    raise RuntimeError("20260723_0032 is forward-only for provider ledger integrity")
