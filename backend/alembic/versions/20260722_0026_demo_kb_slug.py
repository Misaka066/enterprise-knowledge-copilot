"""Add a stable slug for idempotent system knowledge-base bootstrap.

Revision ID: 20260722_0026
Revises: 20260722_0025
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "20260722_0026"
down_revision: str | None = "20260722_0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("knowledge_bases", sa.Column("slug", sa.String(length=96), nullable=True))
    op.create_index("ix_knowledge_bases_slug", "knowledge_bases", ["slug"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_knowledge_bases_slug", table_name="knowledge_bases")
    op.drop_column("knowledge_bases", "slug")
