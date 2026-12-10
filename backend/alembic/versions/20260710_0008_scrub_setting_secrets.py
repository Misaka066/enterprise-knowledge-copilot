"""remove secret fields accidentally persisted in app_settings

Revision ID: 20260710_0008
Revises: 20260620_0007
Create Date: 2026-07-10
"""
from collections.abc import Sequence

from alembic import op

revision: str = "20260710_0008"
down_revision: str | None = "20260620_0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Never select, log, or copy the values: remove the JSON keys in-place.
    op.execute(
        """
        UPDATE app_settings
        SET value = value - 'llm_api_key' - 'embedding_api_key' - 'rerank_api_key'
        WHERE value ?| ARRAY['llm_api_key', 'embedding_api_key', 'rerank_api_key']
        """
    )
    op.create_check_constraint(
        "ck_app_settings_no_secret_keys",
        "app_settings",
        "NOT (value ?| ARRAY['llm_api_key', 'embedding_api_key', 'rerank_api_key'])",
    )


def downgrade() -> None:
    # Removed secrets cannot and must not be reconstructed.
    op.drop_constraint(
        "ck_app_settings_no_secret_keys", "app_settings", type_="check"
    )
