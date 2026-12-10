import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from app.worker.queue import (
    enqueue_extract_graph,
    enqueue_ingest,
    enqueue_reindex,
    enqueue_reparse,
)
from app.worker.tasks import refresh_operational_metrics


class _Session:
    def __init__(self, values):
        self.values = list(values)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def scalar(self, statement):
        return self.values.pop(0)


class WorkerQueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_force_recovery_marker_rejects_non_integer_without_touching_pool(self) -> None:
        pool = AsyncMock()
        with patch("app.worker.queue.get_arq_pool", new=AsyncMock(return_value=pool)) as get_pool:
            for marker in (None, True, 1.5, "2"):
                with self.assertRaises(ValueError):
                    await enqueue_ingest(
                        "invalid-marker",
                        force=True,
                        force_recovery=True,
                        force_recovery_attempt=marker,
                    )

        get_pool.assert_not_awaited()
        pool.enqueue_job.assert_not_awaited()

    async def test_force_recovery_marker_is_propagated_for_ingest_reindex_reparse_and_graph(self) -> None:
        pool = AsyncMock()
        with patch("app.worker.queue.get_arq_pool", new=AsyncMock(return_value=pool)):
            await enqueue_ingest("ingest-job", force=True, force_recovery=True, force_recovery_attempt=2)
            await enqueue_reindex("reindex-job", force=True, force_recovery=True, force_recovery_attempt=3)
            await enqueue_reparse("reparse-job", force=True, force_recovery=True, force_recovery_attempt=4)
            await enqueue_extract_graph(
                "graph-job",
                defer_seconds=15,
                force=True,
                force_recovery=True,
                force_recovery_attempt=5,
            )

        self.assertEqual(
            [
                ("ingest_document", "ingest-job", {"force_recovery": True, "force_recovery_attempt": 2}),
                ("reindex_document", "reindex-job", {"force_recovery": True, "force_recovery_attempt": 3}),
                ("reparse_document", "reparse-job", {"force_recovery": True, "force_recovery_attempt": 4}),
                (
                    "extract_graph",
                    "graph-job",
                    {"_defer_by": 15, "force_recovery": True, "force_recovery_attempt": 5},
                ),
            ],
            [
                (call.args[0], call.args[1], call.kwargs)
                for call in pool.enqueue_job.await_args_list
            ],
        )

    async def test_bootstrap_recovery_can_bypass_a_stale_deterministic_task_id(self) -> None:
        pool = AsyncMock()
        with patch("app.worker.queue.get_arq_pool", new=AsyncMock(return_value=pool)):
            await enqueue_ingest("demo-job", force=True)

        pool.enqueue_job.assert_awaited_once_with("ingest_document", "demo-job")

    async def test_normal_ingestion_keeps_the_deterministic_task_id(self) -> None:
        pool = AsyncMock()
        with patch("app.worker.queue.get_arq_pool", new=AsyncMock(return_value=pool)):
            await enqueue_ingest("regular-job")

        pool.enqueue_job.assert_awaited_once_with(
            "ingest_document", "regular-job", _job_id="ingest:regular-job"
        )

    async def test_operational_refresh_publishes_durable_job_backlog(self) -> None:
        now = datetime.now(timezone.utc)
        session = _Session(
            [
                now - timedelta(seconds=10),
                3,
                now - timedelta(seconds=25),
                2,
                now - timedelta(seconds=30),
                1,
                0,
            ]
        )
        with (
            patch("app.worker.tasks.SessionLocal", return_value=session),
            patch("app.worker.tasks.set_oldest_pending_approval"),
            patch("app.worker.tasks.set_worker_queue_backlog") as backlog,
            patch("app.worker.tasks.set_worker_queue_oldest_age") as oldest,
            patch("app.worker.tasks.set_ingest_governance_backlog") as governance,
            patch(
                "app.worker.tasks.refresh_operational_freshness",
                return_value={"backup_age": 0.0},
            ),
        ):
            result = await refresh_operational_metrics({})

        self.assertEqual(3, result["queue_backlog"])
        self.assertGreaterEqual(result["queue_oldest_age"], 25)
        backlog.assert_called_once_with(3, queue="provider_jobs")
        oldest.assert_called_once()
        governance.assert_called_once()
        self.assertEqual("provider_jobs", oldest.call_args.kwargs["queue"])


if __name__ == "__main__":
    unittest.main()
