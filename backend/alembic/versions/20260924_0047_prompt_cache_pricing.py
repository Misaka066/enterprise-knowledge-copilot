"""Prompt-cache prices on quotes and cached token counts on the ledger.

Revision ID: 20260924_0047
Revises: 20260924_0046

Providers bill input tokens served from, or written to, their prompt cache at
their own prices. A quote may now carry those two prices; a ledger entry keeps
the cached parts of ``token_in`` and the cache unit prices it was reserved
with. Every column is nullable: an existing quote without cache prices keeps
billing cached tokens at its input price, as before.
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "20260924_0047"
down_revision: str | None = "20260924_0046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_QUOTE_COLUMNS = (
    "source_cache_read_price",
    "source_cache_write_price",
    "cache_read_price_usd",
    "cache_write_price_usd",
)
_ENTRY_PRICE_COLUMNS = ("cache_read_unit_price", "cache_write_unit_price")
_ENTRY_TOKEN_COLUMNS = ("token_cache_read", "token_cache_write")


def upgrade() -> None:
    for name in _QUOTE_COLUMNS:
        op.add_column("model_price_quotes", sa.Column(name, sa.Numeric(20, 10), nullable=True))
    for name in _ENTRY_TOKEN_COLUMNS:
        op.add_column("model_cost_entries", sa.Column(name, sa.Integer(), nullable=True))
    for name in _ENTRY_PRICE_COLUMNS:
        op.add_column("model_cost_entries", sa.Column(name, sa.Numeric(20, 10), nullable=True))
    op.create_check_constraint(
        "ck_model_cost_entries_cache_tokens_nonnegative",
        "model_cost_entries",
        "(token_cache_read IS NULL OR token_cache_read >= 0) "
        "AND (token_cache_write IS NULL OR token_cache_write >= 0)",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_model_cost_entries_cache_tokens_nonnegative", "model_cost_entries", type_="check"
    )
    for name in (*_ENTRY_PRICE_COLUMNS, *_ENTRY_TOKEN_COLUMNS):
        op.drop_column("model_cost_entries", name)
    for name in _QUOTE_COLUMNS:
        op.drop_column("model_price_quotes", name)
