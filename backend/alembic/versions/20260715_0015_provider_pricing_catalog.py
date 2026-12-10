"""provider pricing catalog and auditable cost snapshots

Revision ID: 20260715_0015
Revises: 20260713_0014
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20260715_0015"
down_revision: str | None = "20260713_0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        "ck_provider_connections_kind", "provider_connections", type_="check"
    )
    op.create_check_constraint(
        "ck_provider_connections_kind",
        "provider_connections",
        "kind IN ('openai_compatible','ark_multimodal','ollama','cohere','local_bge','dev')",
    )
    op.alter_column(
        "provider_connections",
        "last_tested_at",
        existing_type=sa.DateTime(),
        type_=sa.DateTime(timezone=True),
        postgresql_using="last_tested_at AT TIME ZONE 'UTC'",
        existing_nullable=True,
    )
    op.add_column(
        "provider_connections",
        sa.Column("catalog_provider_id", sa.String(128), nullable=True),
    )
    op.add_column(
        "provider_connections",
        sa.Column("configuration_fingerprint", sa.String(64), nullable=True),
    )

    op.create_table(
        "model_price_quotes",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("provider_connection_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("model", sa.String(256), nullable=False),
        sa.Column("capability", sa.String(24), nullable=False),
        sa.Column("billing_mode", sa.String(24), server_default="per_token", nullable=False),
        sa.Column("source_type", sa.String(32), nullable=False),
        sa.Column("source_ref", sa.String(500), server_default="", nullable=False),
        sa.Column("source_currency", sa.String(3), server_default="USD", nullable=False),
        sa.Column("source_input_price", sa.Numeric(20, 10), nullable=True),
        sa.Column("source_output_price", sa.Numeric(20, 10), nullable=True),
        sa.Column("source_request_price", sa.Numeric(20, 10), nullable=True),
        sa.Column("fx_rate_to_usd", sa.Numeric(20, 10), nullable=True),
        sa.Column("input_price_usd", sa.Numeric(20, 10), nullable=True),
        sa.Column("output_price_usd", sa.Numeric(20, 10), nullable=True),
        sa.Column("request_price_usd", sa.Numeric(20, 10), nullable=True),
        sa.Column("cost_basis", sa.String(24), server_default="provider_price", nullable=False),
        sa.Column("status", sa.String(24), server_default="candidate", nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("source_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("metadata_json", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.CheckConstraint(
            "capability IN ('llm','embedding','rerank','vision','ocr')",
            name="ck_model_price_quotes_capability",
        ),
        sa.CheckConstraint(
            "billing_mode IN ('per_token','per_request','subscription')",
            name="ck_model_price_quotes_billing_mode",
        ),
        sa.CheckConstraint(
            "status IN ('candidate','approved','rejected','superseded')",
            name="ck_model_price_quotes_status",
        ),
        sa.ForeignKeyConstraint(
            ["provider_connection_id"], ["provider_connections.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["approved_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider_connection_id",
            "model",
            "capability",
            "source_type",
            "fingerprint",
            name="uq_model_price_quotes_source_fingerprint",
        ),
    )
    op.create_index(
        "ix_model_price_quotes_provider_connection_id",
        "model_price_quotes",
        ["provider_connection_id"],
    )
    op.create_index("ix_model_price_quotes_model", "model_price_quotes", ["model"])
    op.create_index("ix_model_price_quotes_capability", "model_price_quotes", ["capability"])
    op.create_index("ix_model_price_quotes_status", "model_price_quotes", ["status"])
    op.create_index(
        "uq_model_price_quotes_active",
        "model_price_quotes",
        ["provider_connection_id", "model", "capability"],
        unique=True,
        postgresql_where=sa.text("status = 'approved'"),
    )

    op.add_column(
        "model_cost_entries",
        sa.Column("price_quote_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "model_cost_entries",
        sa.Column("currency", sa.String(3), server_default="USD", nullable=False),
    )
    op.add_column(
        "model_cost_entries",
        sa.Column("billing_mode", sa.String(24), server_default="per_token", nullable=False),
    )
    op.add_column(
        "model_cost_entries",
        sa.Column("cost_basis", sa.String(24), server_default="legacy", nullable=False),
    )
    op.add_column("model_cost_entries", sa.Column("input_unit_price", sa.Numeric(20, 10), nullable=True))
    op.add_column("model_cost_entries", sa.Column("output_unit_price", sa.Numeric(20, 10), nullable=True))
    op.add_column("model_cost_entries", sa.Column("request_unit_price", sa.Numeric(20, 10), nullable=True))
    op.create_foreign_key(
        "fk_model_cost_entries_price_quote",
        "model_cost_entries",
        "model_price_quotes",
        ["price_quote_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_model_cost_entries_price_quote_id", "model_cost_entries", ["price_quote_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_model_cost_entries_price_quote_id", table_name="model_cost_entries")
    op.drop_constraint(
        "fk_model_cost_entries_price_quote", "model_cost_entries", type_="foreignkey"
    )
    for column in (
        "request_unit_price",
        "output_unit_price",
        "input_unit_price",
        "cost_basis",
        "billing_mode",
        "currency",
        "price_quote_id",
    ):
        op.drop_column("model_cost_entries", column)
    op.drop_index("uq_model_price_quotes_active", table_name="model_price_quotes")
    op.drop_index("ix_model_price_quotes_status", table_name="model_price_quotes")
    op.drop_index("ix_model_price_quotes_capability", table_name="model_price_quotes")
    op.drop_index("ix_model_price_quotes_model", table_name="model_price_quotes")
    op.drop_index("ix_model_price_quotes_provider_connection_id", table_name="model_price_quotes")
    op.drop_table("model_price_quotes")
    op.drop_column("provider_connections", "configuration_fingerprint")
    op.drop_column("provider_connections", "catalog_provider_id")
    op.alter_column(
        "provider_connections",
        "last_tested_at",
        existing_type=sa.DateTime(timezone=True),
        type_=sa.DateTime(),
        postgresql_using="last_tested_at AT TIME ZONE 'UTC'",
        existing_nullable=True,
    )
    op.execute(
        "UPDATE provider_connections SET kind='openai_compatible', status='untested' "
        "WHERE kind='ark_multimodal'"
    )
    op.drop_constraint(
        "ck_provider_connections_kind", "provider_connections", type_="check"
    )
    op.create_check_constraint(
        "ck_provider_connections_kind",
        "provider_connections",
        "kind IN ('openai_compatible','ollama','cohere','local_bge','dev')",
    )
