"""Arq WorkerSettings。启动:arq app.worker.settings.WorkerSettings"""
import asyncio

from arq import cron
from arq.connections import RedisSettings

from app.config import settings
from app.db import SessionLocal
from app.observability.logging import configure_logging
from app.observability.metrics import start_worker_metrics
from app.retrieval.segmentation import warmup as warmup_segmenter
from app.services.provider_connection_service import sync_environment_connections
from app.services.demo_service import bootstrap_demo_data
from app.worker.tasks import (
    MAX_JOB_TRIES,
    extract_graph,
    cleanup_demo_sessions,
    cleanup_message_traces,
    expire_memory_records,
    ingest_document,
    reindex_document,
    reparse_document,
    refresh_operational_metrics,
    refresh_model_price_catalog,
    recover_stale_jobs,
    scan_pending_uploads,
    reap_expired_approvals,
    sample_answer_quality,
)


async def _on_startup(ctx) -> None:
    configure_logging(
        debug=settings.debug,
        service="worker",
        environment=settings.environment,
        release=settings.git_sha,
    )
    if settings.metrics_enabled:
        start_worker_metrics(settings.worker_metrics_port)
    # 预加载 jieba 词典,避免首个摄入任务切词时初始化卡顿。
    await asyncio.to_thread(warmup_segmenter)
    async with SessionLocal() as db:
        async with db.begin():
            await sync_environment_connections(db)
        await cleanup_demo_sessions(ctx)
        await bootstrap_demo_data(db)
    await recover_stale_jobs(ctx)


class WorkerSettings:
    functions = [
        ingest_document,
        reindex_document,
        reparse_document,
        extract_graph,
        cleanup_demo_sessions,
        cleanup_message_traces,
        expire_memory_records,
        refresh_model_price_catalog,
        refresh_operational_metrics,
        recover_stale_jobs,
        scan_pending_uploads,
        reap_expired_approvals,
        sample_answer_quality,
    ]
    cron_jobs = [
        cron(expire_memory_records, hour=0, minute=10),
        cron(cleanup_message_traces, hour=0, minute=25),
        cron(cleanup_demo_sessions, minute=0),
        cron(refresh_model_price_catalog, hour=19, minute=10),  # 03:10 Asia/Shanghai
        cron(refresh_operational_metrics, minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55}),
        cron(recover_stale_jobs, minute=set(range(60))),
        cron(scan_pending_uploads, minute=set(range(60))),
        cron(reap_expired_approvals, minute={0, 15, 30, 45}),
        # Q-12: yesterday's answers, 01:40 Asia/Shanghai; returns at once when switched off.
        cron(sample_answer_quality, hour=17, minute=40),
    ]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    on_startup = _on_startup
    max_tries = MAX_JOB_TRIES
    job_timeout = 600
