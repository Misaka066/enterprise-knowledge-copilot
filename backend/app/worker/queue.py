"""Arq 任务入队。复用单个连接池(惰性创建)。"""
from arq import create_pool
from arq.connections import ArqRedis, RedisSettings

from app.config import settings
from app.observability.context import current_context

_pool: ArqRedis | None = None


async def get_arq_pool() -> ArqRedis:
    global _pool
    if _pool is None:
        _pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    return _pool


def _request_context_kwargs() -> dict[str, str]:
    request_id = current_context().get("request_id")
    return {"request_id": request_id} if request_id else {}


def _force_recovery_kwargs(
    *,
    force: bool,
    force_recovery: bool,
    force_recovery_attempt: int | None,
) -> dict[str, object]:
    """Validate and encode the internal recovery generation marker."""

    if force_recovery and not force:
        raise ValueError("force_recovery requires force=True")
    if force_recovery_attempt is not None and not force_recovery:
        raise ValueError("force_recovery_attempt requires force_recovery=True")
    if not force_recovery:
        return {}
    if (
        not isinstance(force_recovery_attempt, int)
        or isinstance(force_recovery_attempt, bool)
        or force_recovery_attempt <= 0
    ):
        raise ValueError("force_recovery_attempt must be a positive integer")
    attempt = force_recovery_attempt
    return {
        "force_recovery": True,
        "force_recovery_attempt": attempt,
    }


async def enqueue_ingest(
    job_id: str,
    *,
    force: bool = False,
    force_recovery: bool = False,
    force_recovery_attempt: int | None = None,
) -> None:
    """Queue an ingestion job.

    The normal deterministic ID deduplicates repeated upload requests. A
    bootstrap recovery can opt out after resetting a failed durable job because
    Arq retains the old result under that deterministic ID.
    """
    recovery_kwargs = _force_recovery_kwargs(
        force=force,
        force_recovery=force_recovery,
        force_recovery_attempt=force_recovery_attempt,
    )
    pool = await get_arq_pool()
    kwargs = _request_context_kwargs()
    kwargs.update(recovery_kwargs)
    if not force:
        kwargs["_job_id"] = f"ingest:{job_id}"
    await pool.enqueue_job("ingest_document", job_id, **kwargs)


async def enqueue_reindex(
    job_id: str,
    *,
    force: bool = False,
    force_recovery: bool = False,
    force_recovery_attempt: int | None = None,
) -> None:
    recovery_kwargs = _force_recovery_kwargs(
        force=force,
        force_recovery=force_recovery,
        force_recovery_attempt=force_recovery_attempt,
    )
    pool = await get_arq_pool()
    kwargs = _request_context_kwargs()
    kwargs.update(recovery_kwargs)
    if not force:
        kwargs["_job_id"] = f"reindex:{job_id}"
    await pool.enqueue_job("reindex_document", job_id, **kwargs)


async def enqueue_reparse(
    job_id: str,
    *,
    force: bool = False,
    force_recovery: bool = False,
    force_recovery_attempt: int | None = None,
) -> None:
    recovery_kwargs = _force_recovery_kwargs(
        force=force,
        force_recovery=force_recovery,
        force_recovery_attempt=force_recovery_attempt,
    )
    pool = await get_arq_pool()
    kwargs = _request_context_kwargs()
    kwargs.update(recovery_kwargs)
    if not force:
        kwargs["_job_id"] = f"reparse:{job_id}"
    await pool.enqueue_job("reparse_document", job_id, **kwargs)


async def enqueue_extract_graph(
    job_id: str,
    *,
    defer_seconds: int = 0,
    force: bool = False,
    force_recovery: bool = False,
    force_recovery_attempt: int | None = None,
) -> None:
    recovery_kwargs = _force_recovery_kwargs(
        force=force,
        force_recovery=force_recovery,
        force_recovery_attempt=force_recovery_attempt,
    )
    pool = await get_arq_pool()
    kwargs = {"_defer_by": max(0, int(defer_seconds))} if defer_seconds > 0 else {}
    kwargs.update(_request_context_kwargs())
    kwargs.update(recovery_kwargs)
    if not force:
        kwargs["_job_id"] = f"extract_graph:{job_id}"
    await pool.enqueue_job("extract_graph", job_id, **kwargs)
