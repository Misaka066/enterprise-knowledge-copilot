"""Separate business publication from technical indexing.

Revision ID: 20260921_0039
Revises: 20260919_0038

I-04/I-05/I-06: a knowledge base chooses whether an indexed version is promoted
automatically or only after an owner accepted it (``publish_policy``). The
decision, its actor and reason live on the version (``publish_status`` and the
``published_*`` columns) so "indexed" no longer implies "serving users".
``processing_options`` carries the version-scoped chunking parameters and the
owner corrections that the ingestion pipeline applies before indexing.
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260921_0039"
down_revision: str | None = "20260919_0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "knowledge_bases",
        sa.Column(
            "publish_policy",
            sa.String(length=16),
            nullable=False,
            server_default="auto",
        ),
    )
    op.add_column(
        "document_versions",
        sa.Column(
            "publish_status",
            sa.String(length=16),
            nullable=False,
            server_default="not_required",
        ),
    )
    op.add_column(
        "document_versions",
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "document_versions",
        sa.Column(
            "published_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "document_versions",
        sa.Column("publish_reason", sa.Text(), nullable=True),
    )
    op.add_column(
        "document_versions",
        sa.Column("publish_idempotency_key", sa.String(), nullable=True),
    )
    op.add_column(
        "document_versions",
        sa.Column(
            "processing_options",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.create_index(
        "ix_document_versions_publish_pending",
        "document_versions",
        ["document_id"],
        postgresql_where=sa.text("publish_status = 'pending'"),
    )
    # Versions already serving users were promoted by the automatic path.
    op.execute(
        "UPDATE document_versions SET publish_status = 'published', "
        "published_at = COALESCE(published_at, updated_at) WHERE is_current"
    )


def downgrade() -> None:
    op.drop_index("ix_document_versions_publish_pending", table_name="document_versions")
    op.drop_column("document_versions", "processing_options")
    op.drop_column("document_versions", "publish_idempotency_key")
    op.drop_column("document_versions", "publish_reason")
    op.drop_column("document_versions", "published_by_id")
    op.drop_column("document_versions", "published_at")
    op.drop_column("document_versions", "publish_status")
    op.drop_column("knowledge_bases", "publish_policy")
