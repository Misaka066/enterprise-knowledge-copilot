"""Enforce unique filenames per knowledge base.

Rename/upload previously used check-then-commit with no constraint, so two
concurrent renames (or a rename racing an upload) could produce duplicate
filenames in one KB; the upload dedup query then hits MultipleResultsFound
and every re-upload of that name fails.  Existing duplicates are renamed
deterministically (stem-<id8>.ext) before the constraint lands.

Revision ID: 20260721_0023
Revises: 20260720_0022
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20260721_0023"
down_revision: str | None = "20260720_0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Deterministically rename all but the oldest document of each duplicate
    # (knowledge_base_id, filename) group: stem-<first 8 of id>.ext.
    op.execute(
        sa.text(
            """
            WITH ranked AS (
                SELECT id,
                       ROW_NUMBER() OVER (
                           PARTITION BY knowledge_base_id, filename
                           ORDER BY created_at, id
                       ) AS rn
                FROM documents
            )
            UPDATE documents d
            SET filename = CASE
                WHEN position('.' in reverse(d.filename)) > 0 THEN
                    left(d.filename, length(d.filename) - position('.' in reverse(d.filename)))
                    || '-' || left(d.id::text, 8)
                    || right(d.filename, position('.' in reverse(d.filename)))
                ELSE d.filename || '-' || left(d.id::text, 8)
            END
            FROM ranked r
            WHERE r.id = d.id AND r.rn > 1
            """
        )
    )
    op.create_unique_constraint(
        "uq_documents_kb_filename", "documents", ["knowledge_base_id", "filename"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_documents_kb_filename", "documents", type_="unique")
