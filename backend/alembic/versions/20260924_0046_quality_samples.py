"""Online answer-quality samples (Q-12).

Revision ID: 20260924_0046
Revises: 20260924_0045

A daily worker job samples delivered, cited answers and has the independent
evaluation judge score them. ``quality_samples`` keeps a redacted snapshot of
each sampled turn with its scores; a low score opens a feedback case with
``source_kind='quality_sample'`` and no feedback row (the column was already
nullable). Retention follows D-11 (30 days, longer while the case is active).
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20260924_0046"
down_revision: str | None = "20260924_0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "quality_samples",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("message_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("messages.id", ondelete="SET NULL"), nullable=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("knowledge_base_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("knowledge_bases.id", ondelete="SET NULL"), nullable=True),
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sample_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("question_text", sa.Text(), server_default="", nullable=False),
        sa.Column("answer_text", sa.Text(), server_default="", nullable=False),
        sa.Column("citations", postgresql.JSONB(astext_type=sa.Text()),
                  server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("judge_provider", sa.String(64), server_default="", nullable=False),
        sa.Column("judge_model", sa.String(128), server_default="", nullable=False),
        sa.Column("scores", postgresql.JSONB(astext_type=sa.Text()),
                  server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("low_score", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("low_score_reasons", postgresql.JSONB(astext_type=sa.Text()),
                  server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("judge_cost", sa.Float(), nullable=True),
        sa.Column("feedback_case_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("feedback_cases.id", ondelete="SET NULL"), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("message_id", name="uq_quality_samples_message_id"),
    )
    op.create_index("ix_quality_samples_sample_date", "quality_samples", ["sample_date"])
    op.create_index("ix_quality_samples_workspace_id", "quality_samples", ["workspace_id"])
    op.create_index("ix_quality_samples_expires_at", "quality_samples", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_quality_samples_expires_at", table_name="quality_samples")
    op.drop_index("ix_quality_samples_workspace_id", table_name="quality_samples")
    op.drop_index("ix_quality_samples_sample_date", table_name="quality_samples")
    op.drop_table("quality_samples")
