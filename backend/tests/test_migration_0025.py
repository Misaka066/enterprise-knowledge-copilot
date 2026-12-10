import importlib.util
from pathlib import Path
from unittest.mock import patch


def _load_migration():
    path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "20260722_0025_demo_sessions_user_budget.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0025_under_test", path)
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


def test_0025_adds_demo_boundaries_and_user_budget_ledger() -> None:
    migration = _load_migration()
    op = _MigrationOp()

    with patch.object(migration, "op", op):
        migration.upgrade()

    assert migration.revision == "20260722_0025"
    assert migration.down_revision == "20260721_0024"

    added_columns = {
        (args[0], args[1].name): args[1]
        for name, args, _ in op.calls
        if name == "add_column"
    }
    assert {"is_demo", "daily_budget_override"} <= {
        name for table, name in added_columns if table == "users"
    }
    assert {"demo_session_id", "expires_at"} <= {
        name for table, name in added_columns if table == "conversations"
    }
    assert {"demo_session_id", "expires_at", "execution_mode"} <= {
        name for table, name in added_columns if table == "agent_runs"
    }
    assert {"message_kind", "agent_run_id"} <= {
        name for table, name in added_columns if table == "messages"
    }

    created_tables = {args[0]: args[1:] for name, args, _ in op.calls if name == "create_table"}
    assert {"user_cost_buckets", "user_preferences"} <= set(created_tables)
    bucket_columns = {
        column.name for column in created_tables["user_cost_buckets"] if hasattr(column, "name")
    }
    assert {
        "user_id",
        "budget_date",
        "spent_cost",
        "reserved_cost",
        "limit_snapshot",
        "carry_in_debt",
    } <= bucket_columns
    preference_columns = {
        column.name for column in created_tables["user_preferences"] if hasattr(column, "name")
    }
    assert {"user_id", "session_id", "key", "expires_at"} <= preference_columns

    unique_constraints = [args for name, args, _ in op.calls if name == "create_unique_constraint"]
    assert ("uq_messages_agent_run_id", "messages", ["agent_run_id"]) in unique_constraints


def test_0025_downgrade_reverses_only_its_additive_schema() -> None:
    migration = _load_migration()
    op = _MigrationOp()

    with patch.object(migration, "op", op):
        migration.downgrade()

    dropped_tables = [args[0] for name, args, _ in op.calls if name == "drop_table"]
    assert dropped_tables == ["user_preferences", "user_cost_buckets"]
    dropped_columns = {(args[0], args[1]) for name, args, _ in op.calls if name == "drop_column"}
    assert {
        ("users", "is_demo"),
        ("users", "daily_budget_override"),
        ("conversations", "demo_session_id"),
        ("conversations", "expires_at"),
        ("agent_runs", "demo_session_id"),
        ("agent_runs", "expires_at"),
        ("agent_runs", "execution_mode"),
        ("messages", "message_kind"),
        ("messages", "agent_run_id"),
    } <= dropped_columns
