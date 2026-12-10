"""bind jobs to versions and make current-version promotion concurrency safe

Revision ID: 20260710_0009
Revises: 20260710_0008
Create Date: 2026-07-10
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20260710_0009"
down_revision: str | None = "20260710_0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ingest_jobs",
        sa.Column("document_version_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_index(
        "ix_ingest_jobs_document_version_id",
        "ingest_jobs",
        ["document_version_id"],
    )
    op.create_foreign_key(
        "ingest_jobs_document_version_id_fkey",
        "ingest_jobs",
        "document_versions",
        ["document_version_id"],
        ["id"],
        ondelete="CASCADE",
    )

    # Old Redis payloads do not contain a database job id. Stop ambiguous active rows so
    # the new worker can never attach a legacy payload to the wrong version or KB job.
    op.execute(
        """
        UPDATE ingest_jobs
        SET status = 'failed',
            error = 'stopped by 20260710_0009: legacy queue payload has no exact job identity',
            finished_at = now()
        WHERE status IN ('pending', 'running')
        """
    )

    # Preserve a valid documents.current_version_id. If the pointer is missing or invalid,
    # retain the newest version that was already marked current; never promote an arbitrary
    # failed/staging version merely because it has the largest version number.
    op.execute(
        """
        WITH chosen AS (
            SELECT
                d.id AS document_id,
                COALESCE(valid.id, fallback.id) AS version_id
            FROM documents AS d
            LEFT JOIN document_versions AS valid
              ON valid.id = d.current_version_id
             AND valid.document_id = d.id
            LEFT JOIN LATERAL (
                SELECT dv.id
                FROM document_versions AS dv
                WHERE dv.document_id = d.id AND dv.is_current IS TRUE
                ORDER BY dv.version_no DESC, dv.created_at DESC, dv.id DESC
                LIMIT 1
            ) AS fallback ON TRUE
        )
        UPDATE documents AS d
        SET current_version_id = chosen.version_id
        FROM chosen
        WHERE d.id = chosen.document_id
        """
    )
    op.execute("UPDATE document_versions SET is_current = FALSE WHERE is_current IS TRUE")
    op.execute(
        """
        UPDATE document_versions AS dv
        SET is_current = TRUE
        FROM documents AS d
        WHERE d.current_version_id = dv.id AND dv.document_id = d.id
        """
    )

    # Historical data had no uniqueness constraint. Re-number deterministically before
    # installing the constraint; ids and file paths stay unchanged.
    op.execute(
        """
        WITH ranked AS (
            SELECT
                id,
                row_number() OVER (
                    PARTITION BY document_id
                    ORDER BY version_no ASC, created_at ASC, id ASC
                )::integer AS normalized_version_no
            FROM document_versions
        )
        UPDATE document_versions AS dv
        SET version_no = ranked.normalized_version_no
        FROM ranked
        WHERE dv.id = ranked.id
          AND dv.version_no <> ranked.normalized_version_no
        """
    )

    op.create_unique_constraint(
        "uq_document_versions_document_no",
        "document_versions",
        ["document_id", "version_no"],
    )
    op.create_index(
        "uq_document_versions_one_current",
        "document_versions",
        ["document_id"],
        unique=True,
        postgresql_where=sa.text("is_current"),
    )
    op.create_index(
        "uq_ingest_jobs_active_graph_per_kb",
        "ingest_jobs",
        ["knowledge_base_id"],
        unique=True,
        postgresql_where=sa.text(
            "type = 'extract_graph' AND status IN ('pending', 'running')"
        ),
    )

    # Existing terminal jobs predate version-level identity and may legitimately have
    # no document_version_id. NOT VALID preserves that history while still enforcing
    # the invariant for every new or updated row. Fresh/clean databases are validated.
    op.execute(
        """
        ALTER TABLE ingest_jobs
        ADD CONSTRAINT ck_ingest_jobs_target_identity
        CHECK (
            (
                (type IN ('ingest', 'reindex', 'reparse')
                 AND document_id IS NOT NULL
                 AND document_version_id IS NOT NULL
                 AND knowledge_base_id IS NULL)
                OR
                (type = 'extract_graph'
                 AND document_id IS NULL
                 AND document_version_id IS NULL
                 AND knowledge_base_id IS NOT NULL)
            ) IS TRUE
        ) NOT VALID
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM ingest_jobs
                WHERE NOT (
                    (
                        (type IN ('ingest', 'reindex', 'reparse')
                         AND document_id IS NOT NULL
                         AND document_version_id IS NOT NULL
                         AND knowledge_base_id IS NULL)
                        OR
                        (type = 'extract_graph'
                         AND document_id IS NULL
                         AND document_version_id IS NULL
                         AND knowledge_base_id IS NOT NULL)
                    ) IS TRUE
                )
            ) THEN
                ALTER TABLE ingest_jobs
                VALIDATE CONSTRAINT ck_ingest_jobs_target_identity;
            END IF;
        END $$
        """
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_ingest_jobs_target_identity", "ingest_jobs", type_="check"
    )
    op.drop_index("uq_ingest_jobs_active_graph_per_kb", table_name="ingest_jobs")
    op.drop_index("uq_document_versions_one_current", table_name="document_versions")
    op.drop_constraint(
        "uq_document_versions_document_no", "document_versions", type_="unique"
    )
    op.drop_constraint(
        "ingest_jobs_document_version_id_fkey", "ingest_jobs", type_="foreignkey"
    )
    op.drop_index("ix_ingest_jobs_document_version_id", table_name="ingest_jobs")
    op.drop_column("ingest_jobs", "document_version_id")
