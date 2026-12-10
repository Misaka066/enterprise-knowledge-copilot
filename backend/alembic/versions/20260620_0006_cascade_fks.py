"""cascade foreign keys (core tables)

把核心子表外键改为 ON DELETE CASCADE,删除文档 / 知识库 / 会话时级联清理子行,
而不是触发外键约束 500;``relations.evidence_chunk_id`` 这类"证据指针"改为 SET NULL。

graph 表(entities / relations / entity_mentions)的级联已在 20260620_0005 内联建好,
此处不再重复(其约束名非 ``<table>_<column>_fkey``,重复创建会留下冗余 FK)。

原始外键由 init_schema 内联创建、未显式命名,PostgreSQL 默认命名为
``<table>_<column>_fkey``;按该约定 drop 再以同名重建(带 ondelete)。

Revision ID: 20260620_0006
Revises: 20260620_0005
Create Date: 2026-06-20
"""
from collections.abc import Sequence

from alembic import op

revision: str = "20260620_0006"
down_revision: str | None = "20260620_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# (table, column, ref_table) —— 删除父行时一并删除子行
_CASCADE_FKS: list[tuple[str, str, str]] = [
    ("permissions", "knowledge_base_id", "knowledge_bases"),
    ("permissions", "user_id", "users"),
    ("documents", "knowledge_base_id", "knowledge_bases"),
    ("document_versions", "document_id", "documents"),
    ("chunks", "document_id", "documents"),
    ("chunks", "document_version_id", "document_versions"),
    ("chunks", "knowledge_base_id", "knowledge_bases"),
    ("conversations", "knowledge_base_id", "knowledge_bases"),
    ("conversations", "user_id", "users"),
    ("messages", "conversation_id", "conversations"),
    ("citations", "message_id", "messages"),
    ("citations", "chunk_id", "chunks"),
    ("feedbacks", "message_id", "messages"),
    ("feedbacks", "user_id", "users"),
    ("ingest_jobs", "document_id", "documents"),
    ("eval_questions", "knowledge_base_id", "knowledge_bases"),
    ("eval_runs", "knowledge_base_id", "knowledge_bases"),
]

# relations.evidence_chunk_id 原为裸 UUID 列(无外键)。正式化为 FK 且 SET NULL:
# 删除被引用的 chunk 时把指针置空,而非阻塞删除或留下悬空引用。
_EVIDENCE_FK = "relations_evidence_chunk_id_fkey"


def _fk_name(table: str, column: str) -> str:
    return f"{table}_{column}_fkey"


def _rebuild(table: str, column: str, ref_table: str, ondelete: str | None) -> None:
    name = _fk_name(table, column)
    # IF EXISTS 容忍重复执行;默认命名约定保证能命中原约束
    op.execute(f'ALTER TABLE {table} DROP CONSTRAINT IF EXISTS "{name}"')
    op.create_foreign_key(name, table, ref_table, [column], ["id"], ondelete=ondelete)


def upgrade() -> None:
    for table, column, ref_table in _CASCADE_FKS:
        _rebuild(table, column, ref_table, "CASCADE")
    op.execute(f'ALTER TABLE relations DROP CONSTRAINT IF EXISTS "{_EVIDENCE_FK}"')
    op.create_foreign_key(
        _EVIDENCE_FK, "relations", "chunks", ["evidence_chunk_id"], ["id"], ondelete="SET NULL"
    )


def downgrade() -> None:
    op.execute(f'ALTER TABLE relations DROP CONSTRAINT IF EXISTS "{_EVIDENCE_FK}"')
    for table, column, ref_table in _CASCADE_FKS:
        _rebuild(table, column, ref_table, None)
