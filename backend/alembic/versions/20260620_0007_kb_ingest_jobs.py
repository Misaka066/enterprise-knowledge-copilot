"""kb-level ingest jobs (graph build progress)

把 ``ingest_jobs.document_id`` 改为可空,并新增 ``knowledge_base_id``,让"按知识库"的
图谱构建任务(``extract_graph``)能复用同一张 jobs 表承载进度与状态。

Revision ID: 20260620_0007
Revises: 20260620_0006
Create Date: 2026-06-20
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20260620_0007"
down_revision: str | None = "20260620_0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "ingest_jobs",
        "document_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.add_column(
        "ingest_jobs",
        sa.Column("knowledge_base_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_index(
        "ix_ingest_jobs_knowledge_base_id", "ingest_jobs", ["knowledge_base_id"]
    )
    op.create_foreign_key(
        "ingest_jobs_knowledge_base_id_fkey",
        "ingest_jobs",
        "knowledge_bases",
        ["knowledge_base_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint("ingest_jobs_knowledge_base_id_fkey", "ingest_jobs", type_="foreignkey")
    op.drop_index("ix_ingest_jobs_knowledge_base_id", table_name="ingest_jobs")
    op.drop_column("ingest_jobs", "knowledge_base_id")
    # 还原非空前,先清掉 KB 级(document_id 为空)的 job 行,避免约束冲突。
    op.execute("DELETE FROM ingest_jobs WHERE document_id IS NULL")
    op.alter_column(
        "ingest_jobs",
        "document_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
