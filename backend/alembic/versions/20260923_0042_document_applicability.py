"""Business applicability of documents.

Revision ID: 20260923_0042
Revises: 20260922_0041

I-07: a technical version says what the file contains, not whether the
business rule in it applies today. ``effective_from`` / ``effective_until``
bound the calendar days (inclusive, Asia/Shanghai) on which a document may be
served, and ``supersedes_document_id`` names the document this one replaces.
Retrieval skips documents outside their period and documents replaced by a
successor that has taken effect; a successor that is not yet effective leaves
the old rule in service. All three are optional: documents without them behave as
before.
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260923_0042"
down_revision: str | None = "20260922_0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("effective_from", sa.Date(), nullable=True))
    op.add_column("documents", sa.Column("effective_until", sa.Date(), nullable=True))
    op.add_column(
        "documents",
        sa.Column(
            "supersedes_document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "documents",
        sa.Column("applicability_note", sa.String(length=200), nullable=False, server_default=""),
    )
    op.create_index(
        "ix_documents_supersedes_document_id", "documents", ["supersedes_document_id"]
    )
    op.create_check_constraint(
        "ck_documents_effective_period",
        "documents",
        "effective_from IS NULL OR effective_until IS NULL OR effective_from <= effective_until",
    )


def downgrade() -> None:
    op.drop_constraint("ck_documents_effective_period", "documents", type_="check")
    op.drop_index("ix_documents_supersedes_document_id", table_name="documents")
    op.drop_column("documents", "applicability_note")
    op.drop_column("documents", "supersedes_document_id")
    op.drop_column("documents", "effective_until")
    op.drop_column("documents", "effective_from")
