"""Add users.token_version for JWT revocation.

Admin password resets previously left pre-reset JWTs valid for up to 24h.
Tokens now carry a "ver" claim checked against this column; the reset
endpoint increments it so older tokens fail authentication immediately.
Existing tokens have no claim and are treated as version 0, matching the
column default, so the deploy itself does not log anyone out.

Revision ID: 20260721_0024
Revises: 20260721_0023
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20260721_0024"
down_revision: str | None = "20260721_0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("token_version", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("users", "token_version")
