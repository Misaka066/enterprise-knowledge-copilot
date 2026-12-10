"""daily model cost reservation ledger

Revision ID: 20260710_0010
Revises: 20260710_0009
Create Date: 2026-07-10
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20260710_0010"
down_revision: str | None = "20260710_0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "model_cost_buckets",
        sa.Column("budget_date", sa.Date(), nullable=False),
        sa.Column(
            "spent_cost", sa.Numeric(precision=20, scale=10), server_default="0", nullable=False
        ),
        sa.Column(
            "reserved_cost", sa.Numeric(precision=20, scale=10), server_default="0", nullable=False
        ),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "reserved_cost >= 0", name="ck_model_cost_buckets_reserved_nonnegative"
        ),
        sa.CheckConstraint("spent_cost >= 0", name="ck_model_cost_buckets_spent_nonnegative"),
        sa.PrimaryKeyConstraint("budget_date"),
    )
    op.create_table(
        "model_cost_entries",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("budget_date", sa.Date(), nullable=False),
        sa.Column("purpose", sa.String(), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("input_bytes", sa.Integer(), nullable=False),
        sa.Column("max_output_tokens", sa.Integer(), nullable=False),
        sa.Column("reserved_cost", sa.Numeric(precision=20, scale=10), nullable=False),
        sa.Column(
            "actual_cost", sa.Numeric(precision=20, scale=10), server_default="0", nullable=False
        ),
        sa.Column("token_in", sa.Integer(), nullable=True),
        sa.Column("token_out", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(), server_default="reserved", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("charge_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "actual_cost >= 0", name="ck_model_cost_entries_actual_nonnegative"
        ),
        sa.CheckConstraint(
            "reserved_cost >= 0", name="ck_model_cost_entries_reserved_nonnegative"
        ),
        sa.ForeignKeyConstraint(
            ["budget_date"], ["model_cost_buckets.budget_date"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_model_cost_entries_budget_date", "model_cost_entries", ["budget_date"]
    )
    op.create_index("ix_model_cost_entries_purpose", "model_cost_entries", ["purpose"])
    op.create_index(
        "ix_model_cost_entries_status_expires",
        "model_cost_entries",
        ["status", "expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_model_cost_entries_status_expires", table_name="model_cost_entries")
    op.drop_index("ix_model_cost_entries_purpose", table_name="model_cost_entries")
    op.drop_index("ix_model_cost_entries_budget_date", table_name="model_cost_entries")
    op.drop_table("model_cost_entries")
    op.drop_table("model_cost_buckets")

