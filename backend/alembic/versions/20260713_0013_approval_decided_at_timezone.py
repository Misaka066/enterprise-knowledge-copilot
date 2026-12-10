"""compatibility marker for approval decision timestamp timezone

Revision ID: 20260713_0013
Revises: 20260713_0012
Create Date: 2026-07-13
"""

from collections.abc import Sequence

revision: str = "20260713_0013"
down_revision: str | None = "20260713_0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 0011 already creates approvals.decided_at as TIMESTAMPTZ. Keep this
    # revision number in the published chain without converting stored values.
    pass


def downgrade() -> None:
    pass
