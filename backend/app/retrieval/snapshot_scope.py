"""Trusted, task-local version allowlist for owner-authorized evaluations."""
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID

_versions: ContextVar[tuple[UUID, ...] | None] = ContextVar("snapshot_versions", default=None)


def current_snapshot_versions() -> tuple[UUID, ...] | None:
    return _versions.get()


@contextmanager
def use_snapshot_versions(ids: Sequence[UUID]) -> Iterator[tuple[UUID, ...]]:
    """在当前异步执行上下文内限制所有检索到冻结版本集合。
    
    调用方已完成快照权限和完整性校验；空集合表示不允许任何版本，
    None 才表示普通现行检索。finally 恢复原上下文，避免并发任务互相污染。"""
    versions = tuple(dict.fromkeys(ids))
    token = _versions.set(versions)
    try:
        yield versions
    finally:
        _versions.reset(token)
