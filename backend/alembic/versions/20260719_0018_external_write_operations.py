"""add external write reconciliation ledger

Revision ID: 20260719_0018
Revises: 20260719_0017
Create Date: 2026-07-19
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260719_0018"
down_revision: str | None = "20260719_0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Add only the durable ledger. A "not found" reconciliation creates a
    # fresh AgentStep/Approval attempt, so the existing one-approval-per-step
    # invariant remains intact throughout a blue/green rollback window.
    op.create_table(
        "external_write_operations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_step_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("approval_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("operation", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), server_default="prepared", nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("external_id", sa.String(length=128), nullable=True),
        sa.Column("result", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("reconciliation_note", sa.Text(), nullable=True),
        sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["agent_run_id"], ["agent_runs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["agent_step_id"], ["agent_steps.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["approval_id"], ["approvals.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("approval_id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index("ix_external_write_operations_agent_run_id", "external_write_operations", ["agent_run_id"])
    op.create_index("ix_external_write_operations_agent_step_id", "external_write_operations", ["agent_step_id"])
    op.create_index("ix_external_write_operations_approval_id", "external_write_operations", ["approval_id"])
    op.create_index("ix_external_write_operations_status", "external_write_operations", ["status"])
    op.create_index("ix_external_write_operations_request_hash", "external_write_operations", ["request_hash"])
    op.create_index("ix_external_write_operations_idempotency_key", "external_write_operations", ["idempotency_key"])
    op.create_index("ix_external_write_operations_external_id", "external_write_operations", ["external_id"])


def downgrade() -> None:
    for name in (
        "ix_external_write_operations_external_id",
        "ix_external_write_operations_idempotency_key",
        "ix_external_write_operations_request_hash",
        "ix_external_write_operations_status",
        "ix_external_write_operations_approval_id",
        "ix_external_write_operations_agent_step_id",
        "ix_external_write_operations_agent_run_id",
    ):
        op.drop_index(name, table_name="external_write_operations")
    op.drop_table("external_write_operations")
