import importlib.util
from pathlib import Path
from unittest.mock import patch


def _load_migration():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "20260719_0019_pdf_auto_routing.py"
    spec = importlib.util.spec_from_file_location("migration_0019_under_test", path)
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


def test_0019_adds_non_null_parse_metadata_with_json_default() -> None:
    migration = _load_migration()
    op = _MigrationOp()

    with patch.object(migration, "op", op):
        migration.upgrade()

    assert len(op.calls) == 1
    name, args, _ = op.calls[0]
    assert name == "add_column"
    assert args[0] == "document_versions"
    column = args[1]
    assert column.name == "parse_metadata"
    assert column.nullable is False
    assert "jsonb" in str(column.type).lower()


def test_0019_downgrade_only_drops_parse_metadata() -> None:
    migration = _load_migration()
    op = _MigrationOp()

    with patch.object(migration, "op", op):
        migration.downgrade()

    assert op.calls == [("drop_column", ("document_versions", "parse_metadata"), {})]
