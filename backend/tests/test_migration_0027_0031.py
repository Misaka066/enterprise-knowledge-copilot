import importlib.util
import uuid
from pathlib import Path
from unittest.mock import patch


def _load_migration(filename: str):
    path = Path(__file__).parents[1] / "alembic" / "versions" / filename
    spec = importlib.util.spec_from_file_location(filename.removesuffix(".py"), path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Rows:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def mappings(self):
        return self

    def all(self) -> list[dict]:
        return self._rows


class _Bind:
    def __init__(self, missing_rows: list[dict]) -> None:
        self._missing_rows = missing_rows
        self.calls: list[tuple[str, dict | None]] = []

    def execute(self, statement, params=None):
        sql = str(statement)
        self.calls.append((sql, params))
        if "SELECT workspace.id AS workspace_id" in sql:
            return _Rows(self._missing_rows)
        return _Rows([])


class _MigrationOp:
    def __init__(self, bind: _Bind | None = None) -> None:
        self.bind = bind
        self.calls: list[tuple[str, tuple, dict]] = []

    def get_bind(self):
        assert self.bind is not None
        return self.bind

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return record


def test_0027_repairs_authoritative_owner_membership_before_unique_index() -> None:
    migration = _load_migration("20260723_0027_beta_concurrency.py")
    workspace_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    bind = _Bind([{"workspace_id": workspace_id, "user_id": owner_id}])
    op = _MigrationOp(bind)

    with patch.object(migration, "op", op):
        migration.upgrade()

    update_sql = [args[0] for name, args, _ in op.calls if name == "execute"]
    assert "member.user_id <> workspace.owner_id" in update_sql[0]
    assert "member.user_id = workspace.owner_id" in update_sql[1]
    insert_call = next(call for call in bind.calls if "INSERT INTO workspace_members" in call[0])
    assert insert_call[1]["workspace_id"] == workspace_id
    assert insert_call[1]["user_id"] == owner_id
    assert isinstance(insert_call[1]["id"], uuid.UUID)
    create_index_position = next(
        index for index, call in enumerate(op.calls) if call[0] == "create_index"
    )
    assert create_index_position > 1


def test_0031_adds_and_backfills_ai_consume_capability() -> None:
    migration = _load_migration("20260723_0031_ai_consume_permission.py")
    op = _MigrationOp()

    with patch.object(migration, "op", op):
        migration.upgrade()

    assert migration.revision == "20260723_0031"
    assert migration.down_revision == "20260723_0030"
    add_column = op.calls[0]
    assert add_column[0] == "add_column"
    assert add_column[1][0] == "permissions"
    column = add_column[1][1]
    assert column.name == "can_consume_ai"
    assert column.nullable is False
    assert "level IN ('write', 'owner')" in op.calls[1][1][0]


def test_0033_adds_nullable_provider_request_fingerprint() -> None:
    migration = _load_migration("20260724_0033_provider_call_fingerprint.py")
    op = _MigrationOp()

    with patch.object(migration, "op", op):
        migration.upgrade()

    assert migration.revision == "20260724_0033"
    assert migration.down_revision == "20260723_0032"
    add_column = op.calls[0]
    assert add_column[0] == "add_column"
    assert add_column[1][0] == "model_cost_entries"
    column = add_column[1][1]
    assert column.name == "request_fingerprint"
    assert column.nullable is True
    constraint = op.calls[1]
    assert constraint[0] == "create_check_constraint"
    assert constraint[1][0] == "ck_model_cost_entries_request_fingerprint_length"
    assert "char_length(request_fingerprint) = 64" in constraint[1][2]
