"""快照是完整allowlist，不是当前版本的额外补充。"""
import asyncio
import uuid
import pytest
from sqlalchemy.dialects import postgresql
from app.retrieval.snapshot_scope import current_snapshot_versions, use_snapshot_versions
from app.retrieval.vector_search import served_version_condition
from app.retrieval.neighbors import neighbor_statement


def sql(expr):
    return str(expr.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_scope_limits_full_set_and_restores():
    old = uuid.uuid4()
    with use_snapshot_versions([old]):
        query = sql(served_version_condition())
        assert str(old) in query
        assert "current_version_id" not in query
        assert "effective_from" not in query
        assert "current_version_id" not in sql(neighbor_statement([(old, 1)], [uuid.uuid4()]))
        with pytest.raises(ValueError, match="mutually_exclusive"):
            served_version_condition([uuid.uuid4()])
    assert current_snapshot_versions() is None
    assert "current_version_id" in sql(served_version_condition())


def test_empty_snapshot_does_not_fall_back_to_live():
    with use_snapshot_versions([]):
        assert "1 != 1" in sql(served_version_condition())


@pytest.mark.asyncio
async def test_concurrent_scopes_are_isolated():
    first, second = uuid.uuid4(), uuid.uuid4()
    async def read(value):
        with use_snapshot_versions([value]):
            await asyncio.sleep(0)
            return current_snapshot_versions()
    assert await asyncio.gather(read(first), read(second)) == [(first,), (second,)]
