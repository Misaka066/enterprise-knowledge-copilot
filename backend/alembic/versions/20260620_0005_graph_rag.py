"""graph rag tables (entities / relations / entity_mentions)

Revision ID: 20260620_0005
Revises: 20260618_0004
Create Date: 2026-06-20
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql

revision: str = "20260620_0005"
down_revision: str | None = "20260618_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_table(name: str) -> bool:
    return inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    # 幂等:某些历史库的 init schema(0001)曾内联建过这三张图谱表(且为非级联 FK)。
    # 若表已存在则跳过创建,避免 `alembic upgrade head` 在这类库上撞 DuplicateTableError;
    # 全新库则在此创建(带 ON DELETE CASCADE 外键,与 app/models/graph.py 对齐)。
    if not _has_table("entities"):
        op.create_table(
            "entities",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
            sa.Column("knowledge_base_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("type", sa.String(), nullable=False, server_default=""),
            sa.Column("description", sa.Text(), nullable=False, server_default=""),
            sa.ForeignKeyConstraint(["knowledge_base_id"], ["knowledge_bases.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_entities_knowledge_base_id", "entities", ["knowledge_base_id"])
        op.create_index("ix_entities_name", "entities", ["name"])

    if not _has_table("relations"):
        op.create_table(
            "relations",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
            sa.Column("knowledge_base_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("source_entity_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("target_entity_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("relation_type", sa.String(), nullable=False, server_default=""),
            sa.Column("evidence_chunk_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.ForeignKeyConstraint(["knowledge_base_id"], ["knowledge_bases.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["source_entity_id"], ["entities.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["target_entity_id"], ["entities.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_relations_knowledge_base_id", "relations", ["knowledge_base_id"])

    if not _has_table("entity_mentions"):
        op.create_table(
            "entity_mentions",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
            sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("chunk_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("char_start", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("char_end", sa.Integer(), nullable=False, server_default="0"),
            sa.ForeignKeyConstraint(["entity_id"], ["entities.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["chunk_id"], ["chunks.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_entity_mentions_entity_id", "entity_mentions", ["entity_id"])
        op.create_index("ix_entity_mentions_chunk_id", "entity_mentions", ["chunk_id"])


def downgrade() -> None:
    # Historical databases may have created these tables before Alembic owned
    # them. Without durable ownership metadata, dropping them can destroy data
    # that this revision did not create.
    raise RuntimeError("20260620_0005 is forward-only because graph table ownership is unknown")
