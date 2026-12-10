"""Intake queue for reported turns.

Revision ID: 20260922_0040
Revises: 20260921_0039

O-02: an ``issue_report`` (or a ``not_useful`` rating with a comment) used to
stop at the ``feedbacks`` row. A ``feedback_case`` gives it an owner, a
status, the corrected knowledge version, a regression result and the reply
the reporter sees. The case keeps a redacted snapshot of the reported turn
(question, answer, verification, cited sources) so handlers work from that
one turn and never from the whole conversation, and so the record survives
the reporter deleting the conversation or a knowledge base being removed.
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260922_0040"
down_revision: str | None = "20260921_0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "feedback_cases",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "feedback_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("feedbacks.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "knowledge_base_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("knowledge_bases.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "scope_knowledge_base_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "conversation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "message_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("messages.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "reporter_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("source_kind", sa.String(length=24), nullable=False, server_default="issue_report"),
        sa.Column("reporter_reason", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("reporter_comment", sa.Text(), nullable=False, server_default=""),
        sa.Column("question_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("answer_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("verification_status", sa.String(length=24), nullable=True),
        sa.Column("verification_reason", sa.String(length=64), nullable=True),
        sa.Column(
            "citations",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="open"),
        sa.Column("category", sa.String(length=32), nullable=False, server_default=""),
        sa.Column(
            "assignee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "linked_document_version_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("document_versions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "linked_eval_question_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("eval_questions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "regression_status", sa.String(length=16), nullable=False, server_default="not_run"
        ),
        sa.Column("regression_detail", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("regression_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("handler_note", sa.Text(), nullable=False, server_default=""),
        sa.Column("user_visible_reply", sa.Text(), nullable=False, server_default=""),
        sa.Column("replied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_transition_key", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("feedback_id", name="uq_feedback_cases_feedback_id"),
    )
    op.create_index("ix_feedback_cases_workspace_status", "feedback_cases", ["workspace_id", "status"])
    op.create_index("ix_feedback_cases_message_id", "feedback_cases", ["message_id"])
    op.create_index("ix_feedback_cases_reporter_id", "feedback_cases", ["reporter_id"])
    op.create_index("ix_feedback_cases_knowledge_base_id", "feedback_cases", ["knowledge_base_id"])


def downgrade() -> None:
    op.drop_index("ix_feedback_cases_knowledge_base_id", table_name="feedback_cases")
    op.drop_index("ix_feedback_cases_reporter_id", table_name="feedback_cases")
    op.drop_index("ix_feedback_cases_message_id", table_name="feedback_cases")
    op.drop_index("ix_feedback_cases_workspace_status", table_name="feedback_cases")
    op.drop_table("feedback_cases")
