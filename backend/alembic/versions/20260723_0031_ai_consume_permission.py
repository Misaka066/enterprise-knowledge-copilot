"""Add explicit AI-consumption capability to knowledge-base permissions.

Revision ID: 20260723_0031
Revises: 20260723_0030
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "20260723_0031"
down_revision: str | None = "20260723_0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "permissions",
        sa.Column(
            "can_consume_ai",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )
    # Preserve existing eval/debug access during upgrade. New grants remain
    # explicit and default to false.
    op.execute(
        """
        UPDATE permissions
        SET can_consume_ai = true
        WHERE level IN ('write', 'owner')
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "20260723_0031 is forward-only because removing an authorization "
        "capability would silently widen access"
    )
