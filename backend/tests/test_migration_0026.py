import importlib.util
from pathlib import Path
from unittest.mock import patch


def _load_migration():
    path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "20260722_0026_demo_kb_slug.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0026_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _MigrationOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return record


def test_0026_adds_unique_kb_slug_for_idempotent_demo_bootstrap() -> None:
    migration = _load_migration()
    op = _MigrationOp()

    with patch.object(migration, "op", op):
        migration.upgrade()

    assert migration.revision == "20260722_0026"
    assert migration.down_revision == "20260722_0025"
    assert op.calls[0][0] == "add_column"
    assert op.calls[0][1][0] == "knowledge_bases"
    assert op.calls[0][1][1].name == "slug"
    assert op.calls[1] == (
        "create_index",
        ("ix_knowledge_bases_slug", "knowledge_bases", ["slug"]),
        {"unique": True},
    )


def test_0026_downgrade_removes_slug_index_before_column() -> None:
    migration = _load_migration()
    op = _MigrationOp()

    with patch.object(migration, "op", op):
        migration.downgrade()

    assert op.calls == [
        ("drop_index", ("ix_knowledge_bases_slug",), {"table_name": "knowledge_bases"}),
        ("drop_column", ("knowledge_bases", "slug"), {}),
    ]
