"""separate provider connectivity from model discovery

Revision ID: 20260720_0021
Revises: 20260720_0020
Create Date: 2026-07-20
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260720_0021"
down_revision: str | None = "20260720_0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("provider_connections", sa.Column("discovered_models", postgresql.JSONB(), server_default="[]", nullable=False))
    op.add_column("provider_connections", sa.Column("verified_models", postgresql.JSONB(), server_default="[]", nullable=False))
    op.add_column("provider_connections", sa.Column("model_discovery_status", sa.String(length=32), server_default="untested", nullable=False))
    op.add_column("provider_connections", sa.Column("model_discovery_message", sa.String(length=500), nullable=True))
    op.add_column("provider_connections", sa.Column("models_refreshed_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        "ck_provider_connections_model_discovery_status",
        "provider_connections",
        "model_discovery_status IN ('untested','ready','unsupported','auth_failed','unreachable','incompatible','timeout')",
    )
    op.execute("UPDATE provider_connections SET verified_models = available_models")


def downgrade() -> None:
    op.drop_constraint("ck_provider_connections_model_discovery_status", "provider_connections", type_="check")
    for column in (
        "models_refreshed_at",
        "model_discovery_message",
        "model_discovery_status",
        "verified_models",
        "discovered_models",
    ):
        op.drop_column("provider_connections", column)
