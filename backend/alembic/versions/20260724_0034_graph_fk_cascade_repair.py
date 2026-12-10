"""Repair graph FK cascade actions for legacy installs.

Revision ID: 20260724_0034
Revises: 20260724_0033

Historical databases may have created entities/relations/entity_mentions with
non-CASCADE foreign keys (or without evidence_chunk_id SET NULL). Model code
expects CASCADE/SET NULL parity; this migration reconciles constraints without
depending on whether 0005 created the tables.
"""
from collections.abc import Sequence

from alembic import op
from sqlalchemy import inspect


revision: str = "20260724_0034"
down_revision: str | None = "20260724_0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# (table, local_cols, referred_table, referred_cols, ondelete, preferred_name)
_GRAPH_FKS: tuple[tuple[str, tuple[str, ...], str, tuple[str, ...], str, str], ...] = (
    (
        "entities",
        ("knowledge_base_id",),
        "knowledge_bases",
        ("id",),
        "CASCADE",
        "entities_knowledge_base_id_fkey",
    ),
    (
        "relations",
        ("knowledge_base_id",),
        "knowledge_bases",
        ("id",),
        "CASCADE",
        "relations_knowledge_base_id_fkey",
    ),
    (
        "relations",
        ("source_entity_id",),
        "entities",
        ("id",),
        "CASCADE",
        "relations_source_entity_id_fkey",
    ),
    (
        "relations",
        ("target_entity_id",),
        "entities",
        ("id",),
        "CASCADE",
        "relations_target_entity_id_fkey",
    ),
    (
        "relations",
        ("evidence_chunk_id",),
        "chunks",
        ("id",),
        "SET NULL",
        "relations_evidence_chunk_id_fkey",
    ),
    (
        "entity_mentions",
        ("entity_id",),
        "entities",
        ("id",),
        "CASCADE",
        "entity_mentions_entity_id_fkey",
    ),
    (
        "entity_mentions",
        ("chunk_id",),
        "chunks",
        ("id",),
        "CASCADE",
        "entity_mentions_chunk_id_fkey",
    ),
)


def _normalize_ondelete(value: str | None) -> str:
    if not value:
        return "NO ACTION"
    return value.replace(" ", "_").upper()


def _ensure_fk(
    inspector,
    *,
    table: str,
    local_cols: tuple[str, ...],
    referred_table: str,
    referred_cols: tuple[str, ...],
    ondelete: str,
    preferred_name: str,
) -> None:
    if not inspector.has_table(table) or not inspector.has_table(referred_table):
        return
    table_columns = {column["name"] for column in inspector.get_columns(table)}
    if any(column not in table_columns for column in local_cols):
        return

    existing = inspector.get_foreign_keys(table)
    matches = [
        fk
        for fk in existing
        if tuple(fk.get("constrained_columns") or ()) == local_cols
        and fk.get("referred_table") == referred_table
        and tuple(fk.get("referred_columns") or ()) == referred_cols
    ]
    desired = _normalize_ondelete(ondelete)
    for fk in matches:
        if _normalize_ondelete(fk.get("options", {}).get("ondelete")) == desired:
            return
    for fk in matches:
        name = fk.get("name")
        if name:
            op.drop_constraint(name, table, type_="foreignkey")
    op.create_foreign_key(
        preferred_name,
        table,
        referred_table,
        list(local_cols),
        list(referred_cols),
        ondelete=ondelete,
    )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    for table, local_cols, referred_table, referred_cols, ondelete, preferred_name in _GRAPH_FKS:
        _ensure_fk(
            inspector,
            table=table,
            local_cols=local_cols,
            referred_table=referred_table,
            referred_cols=referred_cols,
            ondelete=ondelete,
            preferred_name=preferred_name,
        )
        # Refresh inspector after potential DDL so subsequent lookups see new FKs.
        inspector = inspect(bind)


def downgrade() -> None:
    raise RuntimeError(
        "20260724_0034 is forward-only because repairing cascade FKs is not safely reversible"
    )
