import importlib.util
from pathlib import Path

import pytest


def _load_migration(filename: str, module_name: str):
    path = Path(__file__).parents[1] / "alembic" / "versions" / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_graph_migration_never_drops_tables_with_unknown_ownership() -> None:
    migration = _load_migration(
        "20260620_0005_graph_rag.py",
        "graph_migration_0005",
    )
    with pytest.raises(RuntimeError, match="forward-only"):
        migration.downgrade()


def test_graph_fk_repair_migration_is_forward_only() -> None:
    migration = _load_migration(
        "20260724_0034_graph_fk_cascade_repair.py",
        "graph_migration_0034",
    )
    assert migration.down_revision == "20260724_0033"
    assert len(migration._GRAPH_FKS) >= 6
    with pytest.raises(RuntimeError, match="forward-only"):
        migration.downgrade()
