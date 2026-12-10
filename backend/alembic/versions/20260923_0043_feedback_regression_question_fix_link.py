"""Standalone regression questions and document-level fix links for feedback cases.

Revision ID: 20260923_0043
Revises: 20260923_0042

W-03: a feedback regression re-asked the reporter's words with no history,
so a follow-up such as "那海外呢？" was replayed out of context. Assistant
messages now keep the question the pipeline actually answered
(``standalone_question``) and whether it stands on its own
(``question_resolution``); a case keeps the question it re-asks
(``regression_question``) and where it came from. Existing follow-up cases
are marked ``needs_completion`` so a handler writes the standalone question.

W-04: a fix was pinned to one document version, so publishing the next
version broke a passed regression and deleting the document left a stale
pass. A case now links "this document at this version or later"
(``linked_document_id`` + ``linked_min_version_no``) and records when a
resolved case's fix changed afterwards.
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260923_0043"
down_revision: str | None = "20260923_0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("standalone_question", sa.Text(), nullable=True))
    op.add_column("messages", sa.Column("question_resolution", sa.String(length=16), nullable=True))
    op.add_column(
        "feedback_cases",
        sa.Column("regression_question", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "feedback_cases",
        sa.Column(
            "regression_question_source",
            sa.String(length=20),
            nullable=False,
            server_default="original",
        ),
    )
    op.add_column(
        "feedback_cases",
        sa.Column(
            "linked_document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column("feedback_cases", sa.Column("linked_min_version_no", sa.Integer(), nullable=True))
    op.add_column(
        "feedback_cases",
        sa.Column("fix_changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("feedback_cases", sa.Column("fix_changed_reason", sa.String(length=32), nullable=True))
    op.create_index(
        "ix_feedback_cases_linked_document_id", "feedback_cases", ["linked_document_id"]
    )
    # A reported answer with more than one user turn before it in its
    # conversation may be a follow-up; old messages never recorded whether the
    # planner resolved it, so a handler has to confirm the question.
    op.execute(
        """
        UPDATE feedback_cases AS fc
        SET regression_question = CASE WHEN prior.user_turns >= 2 THEN '' ELSE fc.question_text END,
            regression_question_source = CASE
                WHEN prior.user_turns >= 2 THEN 'needs_completion' ELSE 'original' END
        FROM (
            SELECT fc2.id AS case_id, (
                SELECT count(*) FROM messages AS m
                JOIN messages AS answer ON answer.id = fc2.message_id
                WHERE m.conversation_id = answer.conversation_id
                  AND m.role = 'user'
                  AND m.message_kind = 'chat'
                  AND m.created_at <= answer.created_at
                  AND m.id <> answer.id
            ) AS user_turns
            FROM feedback_cases AS fc2
        ) AS prior
        WHERE prior.case_id = fc.id
        """
    )
    op.execute(
        """
        UPDATE feedback_cases AS fc
        SET linked_document_id = dv.document_id,
            linked_min_version_no = dv.version_no
        FROM document_versions AS dv
        WHERE dv.id = fc.linked_document_version_id
        """
    )


def downgrade() -> None:
    op.drop_index("ix_feedback_cases_linked_document_id", table_name="feedback_cases")
    op.drop_column("feedback_cases", "fix_changed_reason")
    op.drop_column("feedback_cases", "fix_changed_at")
    op.drop_column("feedback_cases", "linked_min_version_no")
    op.drop_column("feedback_cases", "linked_document_id")
    op.drop_column("feedback_cases", "regression_question_source")
    op.drop_column("feedback_cases", "regression_question")
    op.drop_column("messages", "question_resolution")
    op.drop_column("messages", "standalone_question")
