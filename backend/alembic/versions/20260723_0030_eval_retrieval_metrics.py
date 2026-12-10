"""Separate Hit@K, Recall@K and NDCG@K retrieval metrics.

Revision ID: 20260723_0030
Revises: 20260723_0029
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "20260723_0030"
down_revision: str | None = "20260723_0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("eval_runs", sa.Column("hit_at_k", sa.Float(), nullable=True))
    op.add_column("eval_runs", sa.Column("ndcg_at_k", sa.Float(), nullable=True))


def downgrade() -> None:
    raise RuntimeError("20260723_0030 is forward-only for metric contract stability")
