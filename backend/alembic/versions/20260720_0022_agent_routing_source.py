"""record assistant routing provenance on agent runs

Revision ID: 20260720_0022
Revises: 20260720_0021
Create Date: 2026-07-20
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260720_0022"
down_revision: str | None = "20260720_0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agent_runs", sa.Column("source_conversation_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("agent_runs", sa.Column("routing_mode", sa.String(length=16), server_default="explicit", nullable=False))
    op.add_column("agent_runs", sa.Column("routing_reason", sa.String(length=128), server_default="legacy_explicit_task", nullable=False))
    op.create_foreign_key(
        "agent_runs_source_conversation_id_fkey",
        "agent_runs",
        "conversations",
        ["source_conversation_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_agent_runs_source_conversation_id", "agent_runs", ["source_conversation_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_runs_source_conversation_id", table_name="agent_runs")
    op.drop_constraint("agent_runs_source_conversation_id_fkey", "agent_runs", type_="foreignkey")
    op.drop_column("agent_runs", "routing_reason")
    op.drop_column("agent_runs", "routing_mode")
    op.drop_column("agent_runs", "source_conversation_id")
