"""Add demo-session isolation, user budgets and unified task messages.

The migration is additive so the existing API can roll forward before the new
workbench is deployed. Historical conversations remain normal persistent data;
only rows created by a demo token receive a sid and expiry.

Revision ID: 20260722_0025
Revises: 20260721_0024
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "20260722_0025"
down_revision: str | None = "20260721_0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("is_demo", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("users", sa.Column("daily_budget_override", sa.Numeric(20, 10), nullable=True))

    op.add_column("conversations", sa.Column("demo_session_id", sa.String(length=64), nullable=True))
    op.add_column("conversations", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_conversations_demo_session_id", "conversations", ["demo_session_id"])

    op.add_column("agent_runs", sa.Column("demo_session_id", sa.String(length=64), nullable=True))
    op.add_column("agent_runs", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "agent_runs",
        sa.Column("execution_mode", sa.String(length=16), nullable=False, server_default="normal"),
    )
    op.create_index("ix_agent_runs_demo_session_id", "agent_runs", ["demo_session_id"])

    op.add_column(
        "messages",
        sa.Column("message_kind", sa.String(length=16), nullable=False, server_default="chat"),
    )
    op.add_column("messages", sa.Column("agent_run_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_messages_agent_run_id_agent_runs",
        "messages",
        "agent_runs",
        ["agent_run_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_unique_constraint("uq_messages_agent_run_id", "messages", ["agent_run_id"])

    op.add_column(
        "ingest_jobs",
        sa.Column("initiating_user_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "ingest_jobs",
        sa.Column(
            "allow_user_budget_overdraft", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.create_foreign_key(
        "fk_ingest_jobs_initiating_user_id_users",
        "ingest_jobs",
        "users",
        ["initiating_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_ingest_jobs_initiating_user_id", "ingest_jobs", ["initiating_user_id"])

    op.create_table(
        "user_cost_buckets",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("budget_date", sa.Date(), nullable=False),
        sa.Column("spent_cost", sa.Numeric(20, 10), nullable=False, server_default="0"),
        sa.Column("reserved_cost", sa.Numeric(20, 10), nullable=False, server_default="0"),
        sa.Column("limit_snapshot", sa.Numeric(20, 10), nullable=False, server_default="0"),
        sa.Column("carry_in_debt", sa.Numeric(20, 10), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("spent_cost >= 0", name="ck_user_cost_buckets_spent_nonnegative"),
        sa.CheckConstraint("reserved_cost >= 0", name="ck_user_cost_buckets_reserved_nonnegative"),
        sa.CheckConstraint("limit_snapshot >= 0", name="ck_user_cost_buckets_limit_nonnegative"),
        sa.CheckConstraint("carry_in_debt >= 0", name="ck_user_cost_buckets_debt_nonnegative"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "budget_date"),
    )

    op.create_table(
        "user_preferences",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("key", sa.String(length=96), nullable=False),
        sa.Column("value", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default="{}"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "session_id", "key"),
    )
    op.create_index("ix_user_preferences_user_id", "user_preferences", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_user_preferences_user_id", table_name="user_preferences")
    op.drop_table("user_preferences")
    op.drop_table("user_cost_buckets")

    op.drop_index("ix_ingest_jobs_initiating_user_id", table_name="ingest_jobs")
    op.drop_constraint("fk_ingest_jobs_initiating_user_id_users", "ingest_jobs", type_="foreignkey")
    op.drop_column("ingest_jobs", "allow_user_budget_overdraft")
    op.drop_column("ingest_jobs", "initiating_user_id")

    op.drop_constraint("uq_messages_agent_run_id", "messages", type_="unique")
    op.drop_constraint("fk_messages_agent_run_id_agent_runs", "messages", type_="foreignkey")
    op.drop_column("messages", "agent_run_id")
    op.drop_column("messages", "message_kind")

    op.drop_index("ix_agent_runs_demo_session_id", table_name="agent_runs")
    op.drop_column("agent_runs", "execution_mode")
    op.drop_column("agent_runs", "expires_at")
    op.drop_column("agent_runs", "demo_session_id")

    op.drop_index("ix_conversations_demo_session_id", table_name="conversations")
    op.drop_column("conversations", "expires_at")
    op.drop_column("conversations", "demo_session_id")

    op.drop_column("users", "daily_budget_override")
    op.drop_column("users", "is_demo")
