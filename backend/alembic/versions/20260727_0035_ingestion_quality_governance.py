"""Add first-class ingestion governance state and deduplication fingerprints.

Revision ID: 20260727_0035
Revises: 20260724_0034
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260727_0035"
down_revision: str | None = "20260724_0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "document_versions",
        sa.Column("quality_status", sa.String(), nullable=False, server_default="unassessed"),
    )
    op.add_column(
        "document_versions",
        sa.Column("review_status", sa.String(), nullable=False, server_default="not_required"),
    )
    op.add_column(
        "document_versions",
        sa.Column("index_status", sa.String(), nullable=False, server_default="pending"),
    )
    op.add_column(
        "document_versions",
        sa.Column("redaction_status", sa.String(), nullable=False, server_default="pending"),
    )
    op.add_column("document_versions", sa.Column("quality_score", sa.Float(), nullable=True))
    op.add_column(
        "document_versions", sa.Column("normalized_text_hash", sa.String(), nullable=True)
    )
    op.add_column(
        "document_versions",
        sa.Column("duplicate_of_version_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "document_versions",
        sa.Column("reviewed_by_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "document_versions",
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("document_versions", sa.Column("review_reason", sa.Text(), nullable=True))
    op.add_column(
        "document_versions", sa.Column("review_idempotency_key", sa.String(), nullable=True)
    )
    op.add_column(
        "document_versions", sa.Column("candidate_fingerprint", sa.String(), nullable=True)
    )
    op.create_foreign_key(
        "fk_document_versions_duplicate_of",
        "document_versions",
        "document_versions",
        ["duplicate_of_version_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_document_versions_reviewed_by",
        "document_versions",
        "users",
        ["reviewed_by_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_document_versions_normalized_text_hash",
        "document_versions",
        ["normalized_text_hash"],
    )
    op.create_table(
        "document_fingerprints",
        sa.Column("knowledge_base_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_base_id"], ["knowledge_bases.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["document_version_id"], ["document_versions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "knowledge_base_id",
            "kind",
            "fingerprint",
            name="uq_document_fingerprints_kb_kind_value",
        ),
    )
    op.create_index(
        "ix_document_fingerprints_knowledge_base_id",
        "document_fingerprints",
        ["knowledge_base_id"],
    )
    op.create_index(
        "ix_document_fingerprints_document_version_id",
        "document_fingerprints",
        ["document_version_id"],
    )
    op.create_index(
        "ix_document_fingerprints_fingerprint",
        "document_fingerprints",
        ["fingerprint"],
    )
    op.execute(
        """
        WITH ranked AS (
            SELECT id,
                   row_number() OVER (
                       PARTITION BY document_version_id
                       ORDER BY created_at ASC, id ASC
                   ) AS position
            FROM ingest_jobs
            WHERE document_version_id IS NOT NULL
              AND status IN ('pending', 'running')
        )
        UPDATE ingest_jobs
        SET status = 'cancelled',
            retryable = false,
            error = COALESCE(error, 'superseded by ingestion governance migration'),
            finished_at = COALESCE(finished_at, now())
        WHERE id IN (SELECT id FROM ranked WHERE position > 1)
        """
    )
    op.create_index(
        "uq_ingest_jobs_active_document_version",
        "ingest_jobs",
        ["document_version_id"],
        unique=True,
        postgresql_where=sa.text(
            "document_version_id IS NOT NULL AND status IN ('pending', 'running')"
        ),
    )
    op.execute(
        """
        UPDATE document_versions AS version
        SET index_status = 'indexed'
        WHERE EXISTS (
            SELECT 1 FROM chunks
            WHERE chunks.document_version_id = version.id
              AND chunks.embedding IS NOT NULL
        )
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "20260727_0035 is forward-only because governance decisions cannot be safely discarded"
    )
