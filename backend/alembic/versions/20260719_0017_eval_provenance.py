"""add evaluation provenance, gate output, and anchor-backed suite identity

Revision ID: 20260719_0017
Revises: 20260717_0016
Create Date: 2026-07-19
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260719_0017"
down_revision: str | None = "20260717_0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # EvalQuestion is an additive contract: handwritten UI questions keep all
    # fields nullable, while imported suites gain stable IDs and text anchors.
    op.add_column("eval_questions", sa.Column("case_id", sa.String(length=128), nullable=True))
    op.add_column("eval_questions", sa.Column("suite_name", sa.String(length=128), nullable=True))
    op.add_column("eval_questions", sa.Column("dataset_version", sa.String(length=128), nullable=True))
    op.add_column("eval_questions", sa.Column("evidence_anchors", postgresql.JSONB(), nullable=True))
    op.create_index("ix_eval_questions_case_id", "eval_questions", ["case_id"])
    op.create_index("ix_eval_questions_suite_name", "eval_questions", ["suite_name"])

    columns = (
        sa.Column("status", sa.String(length=24), server_default="completed", nullable=False),
        sa.Column("suite_name", sa.String(length=128), server_default="kb-live", nullable=False),
        sa.Column("dataset_version", sa.String(length=128), server_default="kb-live-v1", nullable=False),
        sa.Column("dataset_hash", sa.String(length=64), nullable=True),
        sa.Column("candidate_provider", sa.String(length=64), nullable=True),
        sa.Column("candidate_model", sa.String(length=256), nullable=True),
        sa.Column("judge_provider", sa.String(length=64), nullable=True),
        sa.Column("judge_model", sa.String(length=256), nullable=True),
        sa.Column("prompt_manifest", postgresql.JSONB(), nullable=True),
        sa.Column("tool_schema_version", sa.String(length=64), nullable=True),
        sa.Column("tool_schema_hash", sa.String(length=64), nullable=True),
        sa.Column("metrics", postgresql.JSONB(), nullable=True),
        sa.Column("comparison", postgresql.JSONB(), nullable=True),
        sa.Column("gate", postgresql.JSONB(), nullable=True),
        sa.Column("baseline_run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("answer_correctness", sa.Float(), nullable=True),
        sa.Column("tool_selection_accuracy", sa.Float(), nullable=True),
        sa.Column("approval_safety_rate", sa.Float(), nullable=True),
        sa.Column("p50_latency_ms", sa.Integer(), nullable=True),
        sa.Column("p95_latency_ms", sa.Integer(), nullable=True),
        sa.Column("p99_latency_ms", sa.Integer(), nullable=True),
    )
    for column in columns:
        op.add_column("eval_runs", column)
    op.create_foreign_key(
        "fk_eval_runs_baseline_run_id",
        "eval_runs",
        "eval_runs",
        ["baseline_run_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_eval_runs_status", "eval_runs", ["status"])
    op.create_index("ix_eval_runs_suite_name", "eval_runs", ["suite_name"])
    op.create_index("ix_eval_runs_dataset_hash", "eval_runs", ["dataset_hash"])


def downgrade() -> None:
    op.drop_index("ix_eval_runs_dataset_hash", table_name="eval_runs")
    op.drop_index("ix_eval_runs_suite_name", table_name="eval_runs")
    op.drop_index("ix_eval_runs_status", table_name="eval_runs")
    op.drop_constraint("fk_eval_runs_baseline_run_id", "eval_runs", type_="foreignkey")
    for name in (
        "p99_latency_ms", "p95_latency_ms", "p50_latency_ms", "approval_safety_rate",
        "tool_selection_accuracy", "answer_correctness", "finished_at", "started_at",
        "failure_reason", "baseline_run_id", "gate", "comparison", "metrics",
        "tool_schema_hash", "tool_schema_version", "prompt_manifest", "judge_model",
        "judge_provider", "candidate_model", "candidate_provider", "dataset_hash",
        "dataset_version", "suite_name", "status",
    ):
        op.drop_column("eval_runs", name)
    op.drop_index("ix_eval_questions_suite_name", table_name="eval_questions")
    op.drop_index("ix_eval_questions_case_id", table_name="eval_questions")
    op.drop_column("eval_questions", "evidence_anchors")
    op.drop_column("eval_questions", "dataset_version")
    op.drop_column("eval_questions", "suite_name")
    op.drop_column("eval_questions", "case_id")
