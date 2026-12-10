"""multimodal ingestion metadata

Revision ID: 20260618_0004
Revises: 20260618_0003
Create Date: 2026-06-18
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20260618_0004"
down_revision: str | None = "20260618_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("document_versions", sa.Column("parser_profile", sa.String(), nullable=False, server_default="fast"))
    op.add_column("document_versions", sa.Column("parser_name", sa.String(), nullable=False, server_default="native"))
    op.add_column(
        "document_versions",
        sa.Column("parse_warnings", postgresql.JSONB(), nullable=False, server_default="[]"),
    )

    op.create_table(
        "document_assets",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("knowledge_base_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("asset_type", sa.String(), nullable=False),
        sa.Column("file_path", sa.String(), nullable=False),
        sa.Column("source_ref", sa.String(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("parser_name", sa.String(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("bbox", postgresql.JSONB(), nullable=True),
        sa.Column("metadata", postgresql.JSONB(), nullable=False),
        sa.Column("content_hash", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"]),
        sa.ForeignKeyConstraint(["document_version_id"], ["document_versions.id"]),
        sa.ForeignKeyConstraint(["knowledge_base_id"], ["knowledge_bases.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_document_assets_document_id", "document_assets", ["document_id"])
    op.create_index(
        "ix_document_assets_document_version_id",
        "document_assets",
        ["document_version_id"],
    )
    op.create_index("ix_document_assets_knowledge_base_id", "document_assets", ["knowledge_base_id"])

    op.add_column("chunks", sa.Column("block_type", sa.String(), nullable=False, server_default="text"))
    op.add_column("chunks", sa.Column("asset_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_chunks_asset_id_document_assets",
        "chunks",
        "document_assets",
        ["asset_id"],
        ["id"],
    )
    op.add_column("chunks", sa.Column("bbox", postgresql.JSONB(), nullable=True))
    op.add_column("chunks", sa.Column("source_ref", sa.String(), nullable=False, server_default=""))
    op.add_column("chunks", sa.Column("parser_name", sa.String(), nullable=False, server_default="native"))
    op.add_column("chunks", sa.Column("parse_confidence", sa.Float(), nullable=False, server_default="1"))
    op.add_column("chunks", sa.Column("content_hash", sa.String(), nullable=False, server_default=""))
    op.add_column(
        "chunks",
        sa.Column("block_metadata", postgresql.JSONB(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "eval_questions",
        sa.Column("question_type", sa.String(), nullable=False, server_default="text"),
    )


def downgrade() -> None:
    op.drop_column("eval_questions", "question_type")
    op.drop_column("chunks", "block_metadata")
    op.drop_column("chunks", "content_hash")
    op.drop_column("chunks", "parse_confidence")
    op.drop_column("chunks", "parser_name")
    op.drop_column("chunks", "source_ref")
    op.drop_column("chunks", "bbox")
    op.drop_constraint("fk_chunks_asset_id_document_assets", "chunks", type_="foreignkey")
    op.drop_column("chunks", "asset_id")
    op.drop_column("chunks", "block_type")
    op.drop_index("ix_document_assets_knowledge_base_id", table_name="document_assets")
    op.drop_index("ix_document_assets_document_version_id", table_name="document_assets")
    op.drop_index("ix_document_assets_document_id", table_name="document_assets")
    op.drop_table("document_assets")
    op.drop_column("document_versions", "parse_warnings")
    op.drop_column("document_versions", "parser_name")
    op.drop_column("document_versions", "parser_profile")
