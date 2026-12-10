"""Add real-review approver, TTL and self-approval to Agent approval.

Revision ID: 20260807_0036
Revises: 20260727_0035
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260807_0036"
down_revision: str | None = "20260727_0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "approvals",
        sa.Column("approver_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_index("ix_approvals_approver_id", "approvals", ["approver_id"])
    op.create_foreign_key(
        "fk_approvals_approver_id",
        "approvals",
        "users",
        ["approver_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.add_column(
        "approvals",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_approvals_expires_at", "approvals", ["expires_at"])
    op.add_column(
        "approvals",
        sa.Column("self_approval", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("approvals", "self_approval")
    op.drop_index("ix_approvals_expires_at", table_name="approvals")
    op.drop_column("approvals", "expires_at")
    op.drop_constraint("fk_approvals_approver_id", "approvals", type_="foreignkey")
    op.drop_index("ix_approvals_approver_id", table_name="approvals")
    op.drop_column("approvals", "approver_id")