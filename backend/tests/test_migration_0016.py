import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest


def _load_migration():
    path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "20260717_0016_unified_conversations.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0016_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MIGRATION = _load_migration()


class _ScalarResult:
    def __init__(self, value: int):
        self.value = value

    def scalar_one(self) -> int:
        return self.value


class _Bind:
    def __init__(self, scope_counts: list[int]):
        self.scope_counts = scope_counts
        self.statements: list[str] = []

    def execute(self, statement):
        self.statements.append(str(statement))
        return _ScalarResult(sum(count != 1 for count in self.scope_counts))


class _MigrationOp:
    def __init__(self, scope_counts: list[int]):
        self.bind = _Bind(scope_counts)
        self.calls: list[tuple[str, tuple, dict]] = []

    def get_bind(self):
        return self.bind

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return record


@pytest.mark.parametrize("scope_counts", [[0], [2]])
def test_downgrade_rejects_lossy_scope_before_mutation(scope_counts: list[int]) -> None:
    migration_op = _MigrationOp(scope_counts)

    with patch.object(MIGRATION, "op", migration_op):
        with pytest.raises(RuntimeError, match="exactly one knowledge-base scope"):
            MIGRATION.downgrade()

    assert migration_op.calls == []
    assert len(migration_op.bind.statements) == 1
    preflight = migration_op.bind.statements[0]
    assert "LEFT JOIN conversation_knowledge_bases" in preflight
    assert "HAVING count(scope.knowledge_base_id) <> 1" in preflight


def test_downgrade_backfills_the_unique_scope_before_dropping_schema() -> None:
    migration_op = _MigrationOp([1, 1])

    with patch.object(MIGRATION, "op", migration_op):
        MIGRATION.downgrade()

    first_name, first_args, _ = migration_op.calls[0]
    assert first_name == "execute"
    update = first_args[0]
    assert "FROM conversation_knowledge_bases AS scope" in update
    assert "WHERE c.id = scope.conversation_id" in update
    assert "min(" not in update.lower()
    assert any(name == "drop_table" for name, _, _ in migration_op.calls[1:])
