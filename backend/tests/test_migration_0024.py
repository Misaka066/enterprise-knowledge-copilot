import importlib.util
from pathlib import Path
from unittest.mock import patch


def _load_migration():
    path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "20260721_0024_user_token_version.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0024_under_test", path)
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


def test_0024_adds_non_null_token_version_with_zero_default() -> None:
    migration = _load_migration()
    op = _MigrationOp()

    with patch.object(migration, "op", op):
        migration.upgrade()

    assert len(op.calls) == 1
    name, args, _ = op.calls[0]
    assert name == "add_column"
    assert args[0] == "users"
    column = args[1]
    assert column.name == "token_version"
    assert column.nullable is False
    # 旧行与旧 token（无 ver 声明）都按版本 0 处理，部署不会踢掉现有会话。
    assert column.server_default is not None and column.server_default.arg == "0"


def test_0024_links_after_0023_and_downgrade_drops_column() -> None:
    migration = _load_migration()
    assert migration.revision == "20260721_0024"
    assert migration.down_revision == "20260721_0023"

    op = _MigrationOp()
    with patch.object(migration, "op", op):
        migration.downgrade()

    assert op.calls == [("drop_column", ("users", "token_version"), {})]
