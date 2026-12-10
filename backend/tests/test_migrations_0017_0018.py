import importlib.util
from pathlib import Path
from unittest.mock import patch


def _load_migration(name: str):
    path = Path(__file__).parents[1] / "alembic" / "versions" / name
    spec = importlib.util.spec_from_file_location(f"migration_{name}_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MIGRATION_0017 = _load_migration("20260719_0017_eval_provenance.py")
MIGRATION_0018 = _load_migration("20260719_0018_external_write_operations.py")


class _MigrationOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return record


def test_0017_is_additive_for_existing_eval_rows() -> None:
    op = _MigrationOp()

    with patch.object(MIGRATION_0017, "op", op):
        MIGRATION_0017.upgrade()

    names = [name for name, _, _ in op.calls]
    assert "add_column" in names
    assert "create_foreign_key" in names
    assert "drop_column" not in names
    assert "alter_column" not in names
    added_eval_question_columns = [
        args[1].name
        for name, args, _ in op.calls
        if name == "add_column" and args[0] == "eval_questions"
    ]
    assert "question_type" not in added_eval_question_columns
    added_eval_run_columns = [args[1].name for name, args, _ in op.calls if name == "add_column" and args[0] == "eval_runs"]
    assert {"status", "dataset_hash", "baseline_run_id", "p99_latency_ms"}.issubset(added_eval_run_columns)


def test_0017_downgrade_does_not_remove_question_type_owned_by_0004() -> None:
    op = _MigrationOp()

    with patch.object(MIGRATION_0017, "op", op):
        MIGRATION_0017.downgrade()

    dropped_eval_question_columns = [
        args[1]
        for name, args, _ in op.calls
        if name == "drop_column" and args[0] == "eval_questions"
    ]
    assert "question_type" not in dropped_eval_question_columns


def test_0018_adds_a_cascading_ledger_without_mutating_approval_uniqueness() -> None:
    op = _MigrationOp()

    with patch.object(MIGRATION_0018, "op", op):
        MIGRATION_0018.upgrade()

    names = [name for name, _, _ in op.calls]
    assert names[0] == "create_table"
    assert "drop_constraint" not in names
    assert "alter_column" not in names
    create_args = op.calls[0][1]
    foreign_keys = [column for column in create_args if column.__class__.__name__ == "ForeignKeyConstraint"]
    assert len(foreign_keys) == 3
    assert all(foreign_key.elements[0].ondelete == "CASCADE" for foreign_key in foreign_keys)
    indexes = [args[0] for name, args, _ in op.calls if name == "create_index"]
    assert "ix_external_write_operations_approval_id" in indexes
