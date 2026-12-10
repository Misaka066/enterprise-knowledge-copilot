"""preserve citation source snapshots across chunk replacement

Revision ID: 20260720_0020
Revises: 20260719_0019
Create Date: 2026-07-20
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260720_0020"
down_revision: str | None = "20260719_0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("citations", sa.Column("source_document_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("citations", sa.Column("source_document_version_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("citations", sa.Column("source_filename", sa.String(), server_default="", nullable=False))
    op.add_column("citations", sa.Column("source_version_no", sa.Integer(), server_default="0", nullable=False))
    op.add_column("citations", sa.Column("source_ref", sa.String(), server_default="", nullable=False))
    op.add_column("citations", sa.Column("source_knowledge_base_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("citations", sa.Column("source_knowledge_base_name", sa.String(), server_default="", nullable=False))
    op.add_column("citations", sa.Column("source_chunk_seq", sa.Integer(), server_default="0", nullable=False))

    op.execute(
        """
        UPDATE citations AS citation
        SET source_document_id = chunk.document_id,
            source_document_version_id = chunk.document_version_id,
            source_filename = document.filename,
            source_version_no = version.version_no,
            source_ref = COALESCE(chunk.source_ref, ''),
            source_knowledge_base_id = chunk.knowledge_base_id,
            source_knowledge_base_name = knowledge_base.name,
            source_chunk_seq = chunk.seq
        FROM chunks AS chunk
        JOIN documents AS document ON document.id = chunk.document_id
        JOIN document_versions AS version ON version.id = chunk.document_version_id
        JOIN knowledge_bases AS knowledge_base ON knowledge_base.id = chunk.knowledge_base_id
        WHERE citation.chunk_id = chunk.id
        """
    )
    op.drop_constraint("citations_chunk_id_fkey", "citations", type_="foreignkey")
    op.alter_column("citations", "chunk_id", existing_type=postgresql.UUID(as_uuid=True), nullable=True)
    op.create_foreign_key(
        "citations_chunk_id_fkey",
        "citations",
        "chunks",
        ["chunk_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    # A citation whose source chunk was deleted cannot satisfy the old NOT NULL
    # contract, so remove only those rows before restoring the historical FK.
    op.execute("DELETE FROM citations WHERE chunk_id IS NULL")
    op.drop_constraint("citations_chunk_id_fkey", "citations", type_="foreignkey")
    op.alter_column("citations", "chunk_id", existing_type=postgresql.UUID(as_uuid=True), nullable=False)
    op.create_foreign_key(
        "citations_chunk_id_fkey",
        "citations",
        "chunks",
        ["chunk_id"],
        ["id"],
        ondelete="CASCADE",
    )
    for column in (
        "source_chunk_seq",
        "source_knowledge_base_name",
        "source_knowledge_base_id",
        "source_ref",
        "source_version_no",
        "source_filename",
        "source_document_version_id",
        "source_document_id",
    ):
        op.drop_column("citations", column)
