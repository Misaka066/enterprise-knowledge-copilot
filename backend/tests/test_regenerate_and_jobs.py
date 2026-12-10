"""Task 2/3 新增逻辑单测:图谱进度回调 / extract_graph 任务生命周期 /
重生成-拒答闭环 / 核验后分片下发 / 新增设置开关。

全部用 Dev/假对象,无需真实 DB 或外部服务。
"""
import asyncio
import unittest
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from arq import Retry
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.v1.knowledge_bases import build_graph_endpoint
from app.graph.builder import build_graph
from app.ingestion.antivirus import AntivirusUnavailable
from app.ingestion.pipeline import IngestionResult
from app.models.document import Document, DocumentVersion
from app.models.ingest_job import IngestJob
from app.models.knowledge_base import KnowledgeBase
from app.providers.base import LLMResult
from app.providers.gateway import ProviderCallContext, ProviderGateway
from app.observability.cost_context import (
    CostAttribution,
    current_cost_attribution,
    next_provider_call_sequence,
)
from app.rag.agent.graph import regenerate_answer
from app.rag.generator import FALLBACK_NO_CONTEXT
from app.retrieval.vector_search import Candidate
from app.services.graph_job_service import create_and_enqueue_graph_job
from app.services.settings_service import default_settings
from app.worker.queue import enqueue_extract_graph, enqueue_ingest
from app.worker.tasks import (
    _claim_job_attempt,
    _persist_job_heartbeat,
    _persist_job_progress,
    extract_graph,
    ingest_document,
    recover_stale_jobs,
    scan_pending_uploads,
)
from app.services.demo_service import _ensure_demo_document


def _candidate(content: str = "报销周期为 7 个工作日。", *, chunk_id: uuid.UUID | None = None) -> Candidate:
    return Candidate(
        chunk_id=chunk_id or uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=0,
        content=content,
        heading_path="制度",
        page_from=1,
        page_to=1,
        score=0.8,
    )


def _chunk(content: str):
    cid = uuid.uuid4()
    return SimpleNamespace(id=cid, content=content, char_start=0, char_end=len(content))


class FakeBuildSession:
    def __init__(self, chunks):
        self.chunks = chunks
        self.added = []

    async def execute(self, statement):
        return None

    async def scalars(self, statement):
        return list(self.chunks)

    async def flush(self):
        return None

    def add(self, item):
        self.added.append(item)


class _Verdict:
    """轻量 VerificationResult 替身(只用到 regenerate/stream 引用的字段)。"""

    def __init__(self, status, supported, answer, confidence=0.5, reason=""):
        self.status = status
        self.supported = supported
        self.answer = answer
        self.confidence = confidence
        self.reason = reason
        self.citations = []


class FakeGenLLM:
    """按调用顺序返回不同 generate 内容;不实现 stream(prepared 路径不该用到)。"""

    def __init__(self, contents):
        self._contents = list(contents)
        self.calls = 0

    async def generate(self, messages, **kwargs) -> LLMResult:
        content = self._contents[min(self.calls, len(self._contents) - 1)]
        self.calls += 1
        return LLMResult(content=content)


class BuildGraphProgressTest(unittest.IsolatedAsyncioTestCase):
    async def test_progress_cb_reports_monotonic_10_to_95(self) -> None:
        kb = uuid.uuid4()
        db = FakeBuildSession(
            [
                _chunk("差旅报销制度规定报销周期为七个工作日。"),
                _chunk("超标费用需要部门经理审批后报销。"),
                _chunk("发票需在月底前提交财务部门。"),
            ]
        )
        progress: list[int] = []

        async def cb(value: int) -> None:
            progress.append(value)

        await build_graph(db, kb, runtime_settings={}, progress_cb=cb)

        self.assertEqual(10, progress[0])
        self.assertEqual(95, progress[-1])
        self.assertEqual(progress, sorted(progress))  # 单调不减
        self.assertTrue(all(10 <= p <= 95 for p in progress))


class FakeTaskSession:
    def __init__(self, job):
        self._job = job

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def scalar(self, statement):
        return self._job

    async def scalars(self, statement):
        return [self._job]

    async def get(self, model, object_id, **kwargs):
        if model is IngestJob and object_id == self._job.id:
            return self._job
        return None

    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def flush(self):
        return None

    def add(self, item):
        return None


class AsyncWorkerSessionDouble(AsyncSession):
    """AsyncSession-shaped seam so worker attribution branches execute in tests."""

    def __init__(self, job, *, document=None, version=None, knowledge_base=None):
        self.job = job
        self.document = document
        self.version = version
        self.knowledge_base = knowledge_base
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, model, object_id, **kwargs):
        if model is IngestJob and object_id == self.job.id:
            return self.job
        if model is Document and self.document is not None and object_id == self.document.id:
            return self.document
        if model is DocumentVersion and self.version is not None and object_id == self.version.id:
            return self.version
        if model is KnowledgeBase and self.knowledge_base is not None and object_id == self.knowledge_base.id:
            return self.knowledge_base
        return None

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        return None

    async def refresh(self, item, **kwargs):
        return None

    async def flush(self):
        return None

    async def execute(self, statement):
        return None

    async def scalars(self, statement, *args, **kwargs):
        # No feedback case links the promoted document.
        return []


class InMemoryProviderLedger:
    def __init__(self):
        self.rows = {}
        self.identity_errors = []

    async def reserve(self, **kwargs):
        from app.observability.budget import (
            ProviderCallAlreadySettled,
            ProviderCallIdentityConflict,
        )

        provider_call_id = kwargs["provider_call_id"]
        existing = self.rows.get(provider_call_id)
        if existing is not None:
            if existing["idempotency_key"] != kwargs["idempotency_key"]:
                self.identity_errors.append("provider_call_identity_conflict")
                raise ProviderCallIdentityConflict("provider_call_identity_conflict")
            if existing["status"] == "charged":
                self.identity_errors.append("provider_call_already_settled")
                raise ProviderCallAlreadySettled("provider_call_already_settled")
            return existing["reservation"]
        reservation = SimpleNamespace(
            entry_id=uuid.uuid4(),
            provider_call_id=provider_call_id,
            reservation_id=kwargs["reservation_id"],
            idempotency_key=kwargs["idempotency_key"],
        )
        self.rows[provider_call_id] = {
            "idempotency_key": kwargs["idempotency_key"],
            "reservation": reservation,
            "status": "reserved",
        }
        return reservation

    async def settle(self, reservation, **kwargs):
        row = self.rows[reservation.provider_call_id]
        row["status"] = "charged"
        return 0.01


class FailingProvider:
    async def generate(self, messages, **kwargs):
        raise RuntimeError("provider-first")


@asynccontextmanager
async def no_job_heartbeat(job_id, attempt):
    del job_id, attempt
    yield


class WorkerRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_stale_attempt_cannot_complete_or_fail_the_replacement(self) -> None:
        for runner, job_type in ((ingest_document, "ingest"), (extract_graph, "extract_graph")):
            for raises in (False, True):
                with self.subTest(job_type=job_type, raises=raises):
                    kb = KnowledgeBase(id=uuid.uuid4(), workspace_id=uuid.uuid4(), name="kb")
                    document = Document(id=uuid.uuid4(), knowledge_base_id=kb.id, filename="guide.md")
                    version = DocumentVersion(id=uuid.uuid4(), document_id=document.id, scan_status="clean")
                    job = IngestJob(
                        id=uuid.uuid4(), type=job_type, status="pending", attempts=0,
                        knowledge_base_id=kb.id if job_type == "extract_graph" else None,
                        document_id=document.id if job_type == "ingest" else None,
                        document_version_id=version.id if job_type == "ingest" else None,
                    )
                    db = AsyncWorkerSessionDouble(job, document=document, version=version, knowledge_base=kb)

                    async def lose_attempt(*args, **kwargs):
                        self.assertEqual(1, job.attempts)
                        job.attempts = 2
                        job.progress = 42
                        if raises:
                            raise RuntimeError("old attempt failed")
                        return 0 if job_type == "ingest" else {"chunks": 0, "entities": 0, "relations": 0}

                    with (
                        patch("app.worker.tasks.SessionLocal", return_value=db),
                        patch("app.worker.tasks.get_effective_settings", new=AsyncMock(return_value={})),
                        patch("app.worker.tasks.resolve_workspace_runtime_settings", new=AsyncMock(return_value=({}, {}))),
                        patch("app.worker.tasks.current_graph_source_fingerprint", new=AsyncMock(return_value="current")),
                        patch("app.worker.tasks._job_heartbeat", new=no_job_heartbeat),
                        patch("app.worker.tasks.run_ingestion", new=lose_attempt),
                        patch("app.worker.tasks.build_graph", new=lose_attempt),
                    ):
                        outcome = await runner({}, str(job.id))

                    self.assertEqual("skipped", outcome["status"])
                    self.assertEqual(("running", 2, 42, None), (job.status, job.attempts, job.progress, job.error))
                    self.assertEqual(1, db.commits)
                    self.assertIsNone(document.current_version_id)

    async def test_progress_and_heartbeat_updates_require_the_claimed_attempt(self) -> None:
        job = IngestJob(id=uuid.uuid4(), attempts=2)
        db = FakeTaskSession(job)
        db.execute = AsyncMock(return_value=SimpleNamespace(rowcount=0))
        with patch("app.worker.tasks.SessionLocal", return_value=db):
            self.assertFalse(await _persist_job_progress(job.id, 1, 55))
            self.assertFalse(await _persist_job_heartbeat(job.id, 1))
        for call in db.execute.await_args_list:
            statement = call.args[0]
            self.assertIn("ingest_jobs.attempts =", str(statement))
            self.assertEqual(1, statement.compile().params["attempts_1"])

    async def test_clean_pending_jobs_are_dispatched_by_type_during_scanner_outage(self) -> None:
        ids = {name: uuid.uuid4() for name in ("ingest", "reindex", "reparse")}
        ready = [(job_id, name) for name, job_id in ids.items()]
        quarantined = [(uuid.uuid4(), "ingest", uuid.uuid4(), uuid.uuid4(), "pending.md")]
        db = FakeTaskSession(None)
        db.execute = AsyncMock(side_effect=[
            SimpleNamespace(all=lambda: ready), SimpleNamespace(all=lambda: quarantined),
        ])
        enqueuers = {f"enqueue_{name}": AsyncMock() for name in ids}
        with (
            patch("app.worker.tasks.SessionLocal", return_value=db),
            patch.multiple("app.worker.tasks", **enqueuers),
            patch("app.worker.tasks.Path.read_bytes", return_value=b"pending"),
            patch("app.worker.tasks.scan_with_clamav", new=AsyncMock(side_effect=AntivirusUnavailable)),
        ):
            result = await scan_pending_uploads({})
        self.assertEqual(3, result["queued"])
        self.assertEqual(
            ["clean", "pending"],
            [call.args[0].compile().params["scan_status_1"] for call in db.execute.await_args_list],
        )
        for name, job_id in ids.items():
            enqueuers[f"enqueue_{name}"].assert_awaited_once_with(str(job_id))

    async def test_sweep_finishes_cancellation_and_replays_unclaimed_recovery(self) -> None:
        stale = datetime(2000, 1, 1, tzinfo=timezone.utc)
        cancelled = IngestJob(
            id=uuid.uuid4(), type="ingest", status="cancel_requested", attempts=1, heartbeat_at=stale,
        )
        pending = IngestJob(
            id=uuid.uuid4(), type="reparse", status="pending", attempts=2, started_at=stale,
        )
        db = FakeTaskSession(pending)
        db.scalars = AsyncMock(return_value=[cancelled, pending])
        with (
            patch("app.worker.tasks.SessionLocal", return_value=db),
            patch("app.worker.tasks.enqueue_ingest", new=AsyncMock()) as enqueue_ingest,
            patch("app.worker.tasks.enqueue_reparse", new=AsyncMock()) as enqueue_reparse,
        ):
            result = await recover_stale_jobs({})

        self.assertEqual((1, 1), (result["cancelled"], result["recovered"]))
        self.assertEqual("cancelled", cancelled.status)
        self.assertIsNotNone(cancelled.finished_at)
        self.assertFalse(cancelled.retryable)
        enqueue_ingest.assert_not_awaited()
        self.assertIsNotNone(_claim_job_attempt(pending, {"job_try": 1}))
        enqueue_reparse.assert_awaited_once_with(
            str(pending.id), force=True, force_recovery=True, force_recovery_attempt=2
        )
        self.assertGreater(pending.started_at, stale)

    async def test_swept_cancellation_only_restores_an_abandoned_first_document(self) -> None:
        for another_job in (None, uuid.uuid4()):
            with self.subTest(another_job=another_job):
                document = Document(id=uuid.uuid4(), status="parsing", current_version_id=None)
                job = IngestJob(
                    id=uuid.uuid4(), type="ingest", document_id=document.id, status="cancel_requested",
                    heartbeat_at=datetime(2000, 1, 1, tzinfo=timezone.utc), attempts=1,
                )
                db = AsyncWorkerSessionDouble(job, document=document)
                db.scalars = AsyncMock(return_value=[job])
                db.scalar = AsyncMock(return_value=another_job)
                with patch("app.worker.tasks.SessionLocal", return_value=db):
                    await recover_stale_jobs({})

                self.assertEqual("cancelled", job.status)
                self.assertEqual("failed" if another_job is None else "parsing", document.status)


class ExtractGraphTaskTest(unittest.IsolatedAsyncioTestCase):
    async def test_same_arq_try_does_not_reclaim_running_job(self) -> None:
        job = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), document_id=None,
            type="extract_graph", status="running", progress=40, attempts=1,
        )
        with (
            patch("app.worker.tasks.SessionLocal", return_value=FakeTaskSession(job)),
            patch("app.worker.tasks.build_graph", new=AsyncMock()) as build,
        ):
            result = await extract_graph({"job_try": 1}, str(job.id))

        self.assertEqual("skipped", result["status"])
        self.assertEqual(1, job.attempts)
        build.assert_not_awaited()

    async def test_higher_arq_try_reclaims_running_job(self) -> None:
        job = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), document_id=None,
            type="extract_graph", status="running", progress=40, attempts=1,
        )
        with (
            patch("app.worker.tasks.SessionLocal", return_value=FakeTaskSession(job)),
            patch("app.worker.tasks.get_effective_settings", new=AsyncMock(return_value={})),
            patch(
                "app.worker.tasks.build_graph",
                new=AsyncMock(return_value={"chunks": 1, "entities": 0, "relations": 0}),
            ) as build,
        ):
            result = await extract_graph({"job_try": 2}, str(job.id))

        self.assertEqual("completed", result["status"])
        self.assertEqual(2, job.attempts)
        build.assert_awaited_once()

    async def test_same_arq_try_does_not_repeat_failed_job(self) -> None:
        job = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), document_id=None,
            type="extract_graph", status="failed", progress=40, attempts=1,
        )
        with (
            patch("app.worker.tasks.SessionLocal", return_value=FakeTaskSession(job)),
            patch("app.worker.tasks.build_graph", new=AsyncMock()) as build,
        ):
            result = await extract_graph({"job_try": 1}, str(job.id))

        self.assertEqual("skipped", result["status"])
        self.assertEqual(1, job.attempts)
        build.assert_not_awaited()

    async def test_higher_arq_try_reclaims_failed_job(self) -> None:
        job = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), document_id=None,
            type="extract_graph", status="failed", progress=40, attempts=1,
        )
        with (
            patch("app.worker.tasks.SessionLocal", return_value=FakeTaskSession(job)),
            patch("app.worker.tasks.get_effective_settings", new=AsyncMock(return_value={})),
            patch(
                "app.worker.tasks.build_graph",
                new=AsyncMock(return_value={"chunks": 1, "entities": 0, "relations": 0}),
            ) as build,
        ):
            result = await extract_graph({"job_try": 2}, str(job.id))

        self.assertEqual("completed", result["status"])
        self.assertEqual(2, job.attempts)
        build.assert_awaited_once()

    async def test_extract_graph_drives_job_to_completed(self) -> None:
        kb_id = uuid.uuid4()
        job = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=kb_id, document_id=None,
            type="extract_graph", status="pending", progress=0, attempts=0,
        )
        with (
            patch("app.worker.tasks.SessionLocal", return_value=FakeTaskSession(job)),
            patch("app.worker.tasks.get_effective_settings", new=AsyncMock(return_value={})),
            patch(
                "app.worker.tasks.build_graph",
                new=AsyncMock(return_value={"chunks": 2, "entities": 3, "relations": 1}),
            ) as build,
        ):
            result = await extract_graph({}, str(job.id))

        self.assertEqual("completed", job.status)
        self.assertEqual(100, job.progress)
        self.assertIsNotNone(job.finished_at)
        self.assertEqual(1, job.attempts)
        self.assertEqual("completed", result["status"])
        self.assertEqual(3, result["entities"])
        # build_graph 被传入 progress_cb。
        self.assertIn("progress_cb", build.await_args.kwargs)

    async def test_extract_graph_marks_failed_and_reraises(self) -> None:
        kb_id = uuid.uuid4()
        job = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=kb_id, document_id=None,
            type="extract_graph", status="pending", progress=0, attempts=0,
        )
        with (
            patch("app.worker.tasks.SessionLocal", return_value=FakeTaskSession(job)),
            patch("app.worker.tasks.get_effective_settings", new=AsyncMock(return_value={})),
            patch("app.worker.tasks.build_graph", new=AsyncMock(side_effect=RuntimeError("boom"))),
        ):
            with self.assertRaises(RuntimeError):
                await extract_graph({}, str(job.id))

        self.assertEqual("failed", job.status)
        self.assertIn("boom", job.error or "")
        self.assertIsNotNone(job.finished_at)

    async def test_graph_completion_commit_failure_requests_arq_retry(self) -> None:
        job = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), document_id=None,
            type="extract_graph", status="pending", progress=0, attempts=0,
        )

        class FinalCommitFailureSession(FakeTaskSession):
            def __init__(self, target_job):
                super().__init__(target_job)
                self.commits = 0

            async def commit(self):
                self.commits += 1
                if self.commits == 2:
                    self._job.status = "running"
                    raise RuntimeError("graph completion commit failed")

        session = FinalCommitFailureSession(job)
        with (
            patch("app.worker.tasks.SessionLocal", return_value=session),
            patch("app.worker.tasks.get_effective_settings", new=AsyncMock(return_value={})),
            patch(
                "app.worker.tasks.build_graph",
                new=AsyncMock(return_value={"chunks": 1, "entities": 0, "relations": 0}),
            ),
        ):
            with self.assertRaises(Retry):
                await extract_graph({"job_try": 1}, str(job.id))

        self.assertEqual("failed", job.status)
        self.assertEqual(3, session.commits)


class FakeGraphEndpointSession:
    def __init__(self, kb: KnowledgeBase):
        self.kb = kb
        self.added = []
        self.commits = 0
        self.refreshed = []

    async def get(self, model, object_id, **kwargs):
        if model is KnowledgeBase and object_id == self.kb.id:
            return self.kb
        if model is IngestJob:
            return next(
                (item for item in self.added if isinstance(item, IngestJob) and item.id == object_id),
                None,
            )
        return None

    async def scalar(self, statement):
        return None

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1

    async def refresh(self, item):
        self.refreshed.append(item)
        if getattr(item, "id", None) is None:
            item.id = uuid.uuid4()


class GraphBuildEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_graph_build_debounce_is_forwarded_to_the_queue(self) -> None:
        kb = KnowledgeBase(
            id=uuid.uuid4(),
            name="制度库",
            description="",
            embedding_model="dev-embedding",
            status="active",
        )
        db = FakeGraphEndpointSession(kb)

        with patch(
            "app.services.graph_job_service.enqueue_extract_graph", new=AsyncMock()
        ) as enqueue:
            job, created = await create_and_enqueue_graph_job(
                db, kb.id, defer_seconds=15
            )

        self.assertTrue(created)
        enqueue.assert_awaited_once_with(str(job.id), defer_seconds=15)

    async def test_graph_queue_uses_arq_defer_by(self) -> None:
        pool = SimpleNamespace(enqueue_job=AsyncMock())
        with patch("app.worker.queue.get_arq_pool", new=AsyncMock(return_value=pool)):
            await enqueue_extract_graph("graph-job", defer_seconds=15)

        pool.enqueue_job.assert_awaited_once_with(
            "extract_graph",
            "graph-job",
            _job_id="extract_graph:graph-job",
            _defer_by=15,
        )

    async def test_graph_build_marks_job_failed_when_enqueue_fails(self) -> None:
        kb = KnowledgeBase(
            id=uuid.uuid4(),
            name="制度库",
            description="",
            embedding_model="dev-embedding",
            status="active",
        )
        db = FakeGraphEndpointSession(kb)

        with (
            patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()),
            patch("app.api.v1.knowledge_bases.preflight_user_budget", new=AsyncMock()),
            patch(
                "app.services.graph_job_service.enqueue_extract_graph",
                new=AsyncMock(side_effect=RuntimeError("redis down")),
            ),
        ):
            with self.assertRaises(HTTPException):
                await build_graph_endpoint(kb.id, user=SimpleNamespace(id=uuid.uuid4()), db=db)

        jobs = [item for item in db.added if isinstance(item, IngestJob)]
        self.assertEqual(1, len(jobs))
        self.assertEqual("failed", jobs[0].status)
        self.assertIn("redis down", jobs[0].error or "")
        self.assertEqual(2, db.commits)

    async def test_graph_build_recovers_a_crashed_enqueue_lease(self) -> None:
        kb = KnowledgeBase(
            id=uuid.uuid4(),
            name="制度库",
            description="",
            embedding_model="dev-embedding",
            status="active",
        )
        db = FakeGraphEndpointSession(kb)
        leased_job = IngestJob(
            id=uuid.uuid4(),
            knowledge_base_id=kb.id,
            document_id=None,
            document_version_id=None,
            type="extract_graph",
            status="pending",
            progress=0,
            attempts=0,
            started_at=datetime.now(timezone.utc),
        )
        db.added.append(leased_job)

        async def existing_job(statement):
            return leased_job

        db.scalar = existing_job
        with patch(
            "app.services.graph_job_service.enqueue_extract_graph", new=AsyncMock()
        ) as enqueue:
            job, created = await create_and_enqueue_graph_job(db, kb.id)

        self.assertFalse(created)
        self.assertEqual(leased_job.id, job.id)
        self.assertIsNone(leased_job.started_at)
        enqueue.assert_awaited_once_with(str(leased_job.id))


class RegenerateAnswerTest(unittest.IsolatedAsyncioTestCase):
    async def test_supported_draft_returns_without_reretrieval(self) -> None:
        calls: list[dict] = []
        verdict = _Verdict("supported", True, "草稿答案 [1]。", confidence=0.9)
        retrieve = AsyncMock()
        with (
            patch("app.rag.agent.graph.get_llm", return_value=FakeGenLLM(["草稿答案 [1]。"])),
            patch("app.rag.agent.graph.verify_answer_with_llm", new=AsyncMock(return_value=verdict)),
            patch("app.rag.agent.graph.retrieve", new=retrieve),
        ):
            answer, cands, result = await regenerate_answer(
                SimpleNamespace(), "报销时限", [uuid.uuid4()], [_candidate()],
                runtime_settings={}, tool_calls=calls,
            )

        self.assertEqual("草稿答案 [1]。", answer)
        self.assertEqual(1, len(cands))
        retrieve.assert_not_awaited()
        self.assertEqual(["draft_verify"], [c["tool"] for c in calls])
        self.assertTrue(result.supported)

    async def test_unsupported_then_supported_after_regenerate(self) -> None:
        calls: list[dict] = []
        extra = _candidate("补充证据:报销需 7 个工作日内提交。")
        verdicts = [
            _Verdict("partial", False, FALLBACK_NO_CONTEXT, confidence=0.35),
            _Verdict("supported", True, "重生成答案 [1]。", confidence=0.9),
        ]
        retrieve = AsyncMock(return_value=[extra])
        with (
            patch("app.rag.agent.graph.get_llm", return_value=FakeGenLLM(["草稿1", "重生成答案 [1]。"])),
            patch("app.rag.agent.graph.verify_answer_with_llm", new=AsyncMock(side_effect=verdicts)),
            patch("app.rag.agent.graph.retrieve", new=retrieve),
        ):
            answer, cands, result = await regenerate_answer(
                SimpleNamespace(), "报销时限", [uuid.uuid4()], [_candidate()],
                runtime_settings={"max_generation_context_chunks": 6}, tool_calls=calls,
            )

        self.assertEqual("重生成答案 [1]。", answer)
        self.assertTrue(result.supported)
        retrieve.assert_awaited()  # 触发了纠正式重检索
        tools = [c["tool"] for c in calls]
        self.assertIn("draft_verify", tools)
        self.assertIn("regenerate", tools)
        self.assertIn(extra.chunk_id, {c.chunk_id for c in cands})

    async def test_both_unsupported_yields_explicit_refusal(self) -> None:
        calls: list[dict] = []
        verdicts = [
            _Verdict("unsupported", False, FALLBACK_NO_CONTEXT, confidence=0.1),
            _Verdict("unsupported", False, FALLBACK_NO_CONTEXT, confidence=0.1),
        ]
        with (
            patch("app.rag.agent.graph.get_llm", return_value=FakeGenLLM(["草稿1", "草稿2"])),
            patch("app.rag.agent.graph.verify_answer_with_llm", new=AsyncMock(side_effect=verdicts)),
            patch("app.rag.agent.graph.retrieve", new=AsyncMock(return_value=[_candidate()])),
        ):
            answer, cands, result = await regenerate_answer(
                SimpleNamespace(), "报销时限", [uuid.uuid4()], [_candidate()],
                runtime_settings={}, tool_calls=calls,
            )

        self.assertEqual(FALLBACK_NO_CONTEXT, answer)
        self.assertFalse(result.supported)
        self.assertIn("refuse", [c["tool"] for c in calls])


class ProviderCallAttemptIdentityTest(unittest.IsolatedAsyncioTestCase):
    """Worker retries must not reuse a settled attempt's provider call identity."""

    def test_worker_sites_pass_persisted_attempt_to_attribution(self) -> None:
        # The fake session used by the task tests is not an AsyncSession, so the
        # attribution block is skipped at runtime. Assert on the AST instead so
        # deleting the wiring in either worker site fails loudly, while harmless
        # refactors (reformatting, renaming the local) stay green.
        import ast
        import inspect

        from app.worker import tasks as tasks_module

        tree = ast.parse(inspect.getsource(tasks_module))
        wired = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.keyword) and node.arg == "logical_request_attempt"
        ]
        self.assertEqual(
            2, len(wired), "both worker attribution sites must pass an attempt"
        )
        for node in wired:
            self.assertNotIsInstance(
                node.value,
                ast.Constant,
                "attempt must derive from the persisted job, not a literal",
            )

    def test_attempt_is_folded_into_provider_call_identity(self) -> None:
        from app.observability.cost_context import (
            CostAttribution,
            reset_cost_attribution,
            set_cost_attribution,
        )
        from app.providers.gateway import ProviderCallContext

        job_id = uuid.uuid4()

        def key_for(attempt: int | None) -> str:
            token = set_cost_attribution(
                CostAttribution(
                    workspace_id=uuid.uuid4(),
                    user_id=uuid.uuid4(),
                    request_id=str(job_id),
                    logical_request_key=str(job_id),
                    logical_request_attempt=attempt,
                )
            )
            try:
                return ProviderCallContext.current(purpose="embedding").idempotency_key
            finally:
                reset_cost_attribution(token)

        self.assertEqual(f"{job_id}:1:embedding:1", key_for(1))
        self.assertNotEqual(key_for(1), key_for(2))
        # Callers that pass no attempt keep the pre-existing key shape.
        self.assertEqual(f"{job_id}:embedding:1", key_for(None))

    async def test_stale_recovery_advances_attempt(self) -> None:
        # A recovered job re-enters as a new arq job (job_try restarts at 1). If
        # recovery left attempts untouched, the recovered run would re-derive the
        # dead attempt's key while its reservation is still 'reserved' (15 min TTL
        # vs 120 s stale window) -> ProviderCallIdentityConflict instead of a fix.
        from app.worker.tasks import recover_stale_jobs

        job = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), document_id=None,
            type="extract_graph", status="running", progress=40, attempts=1,
            heartbeat_at=datetime(2000, 1, 1, tzinfo=timezone.utc),
        )
        exhausted = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), document_id=None,
            type="extract_graph", status="running", progress=40, attempts=3,
            heartbeat_at=datetime(2000, 1, 1, tzinfo=timezone.utc),
        )

        class _StaleSession(FakeTaskSession):
            async def scalars(self, statement):
                # Bound to the one query recover_stale_jobs issues; a second
                # query should fail loudly rather than silently reuse these rows.
                if getattr(self, "_scalars_called", False):
                    raise AssertionError("unexpected second scalars() call")
                self._scalars_called = True
                return [job, exhausted]

        with (
            patch("app.worker.tasks.SessionLocal", return_value=_StaleSession(job)),
            patch("app.worker.tasks.enqueue_extract_graph", new=AsyncMock()) as enqueue,
        ):
            result = await recover_stale_jobs({})

        self.assertEqual("pending", job.status)
        self.assertEqual(2, job.attempts, "recovery must advance the persisted attempt")
        self.assertEqual(1, result["recovered"])
        enqueue.assert_awaited_once()
        # The retry-limit branch still terminates instead of looping forever.
        self.assertEqual("failed", exhausted.status)
        self.assertEqual(3, exhausted.attempts)

    def test_force_redelivery_does_not_reuse_settled_attempt_for_persisted_attempts_1_and_2(self) -> None:
        for persisted_attempt, marker_base in ((2, 2), (3, 3)):
            pending = IngestJob(status="pending", attempts=persisted_attempt)
            self.assertIsNone(
                _claim_job_attempt(
                    pending,
                    {"job_try": 1},
                    force_recovery=True,
                    force_recovery_attempt=marker_base,
                )
            )
            self.assertEqual(persisted_attempt, pending.attempts)

            duplicate = IngestJob(status="failed", attempts=persisted_attempt)
            self.assertIn(
                "duplicate",
                _claim_job_attempt(
                    duplicate,
                    {"job_try": 1},
                    force_recovery=True,
                    force_recovery_attempt=marker_base,
                ),
            )
            self.assertEqual(persisted_attempt, duplicate.attempts)

            next_delivery = IngestJob(status="failed", attempts=persisted_attempt)
            self.assertIsNone(
                _claim_job_attempt(
                    next_delivery,
                    {"job_try": 2},
                    force_recovery=True,
                    force_recovery_attempt=marker_base,
                )
            )
            self.assertEqual(persisted_attempt + 1, next_delivery.attempts)

    def test_force_marker_claim_is_fail_closed_for_invalid_and_terminal_states(self) -> None:
        for status in ("running", "completed", "cancelled"):
            job = IngestJob(status=status, attempts=2)
            reason = _claim_job_attempt(
                job,
                {"job_try": 1},
                force_recovery=True,
                force_recovery_attempt=2,
            )
            self.assertIsNotNone(reason)
            self.assertEqual(status, job.status)

        cancelled_request = IngestJob(status="cancel_requested", attempts=2)
        reason = _claim_job_attempt(
            cancelled_request,
            {"job_try": 1},
            force_recovery=True,
            force_recovery_attempt=2,
        )
        self.assertIn("cancellation", reason or "")
        self.assertEqual("cancelled", cancelled_request.status)

        for marker in (None, True, 1.5, "2"):
            job = IngestJob(status="pending", attempts=2)
            reason = _claim_job_attempt(
                job,
                {"job_try": 1},
                force_recovery=True,
                force_recovery_attempt=marker,
            )
            self.assertIn("invalid force recovery marker", reason or "")

        pending_wrong_try = IngestJob(status="pending", attempts=2)
        reason = _claim_job_attempt(
            pending_wrong_try,
            {"job_try": 2},
            force_recovery=True,
            force_recovery_attempt=2,
        )
        self.assertIn("invalid force recovery marker", reason or "")

        failed_wrong_generation = IngestJob(status="failed", attempts=0)
        reason = _claim_job_attempt(
            failed_wrong_generation,
            {"job_try": 2},
            force_recovery=True,
            force_recovery_attempt=2,
        )
        self.assertIn("generation is behind", reason or "")

    async def test_stale_recovery_commit_before_force_and_force_offset(self) -> None:
        job = IngestJob(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            type="extract_graph",
            status="running",
            attempts=1,
            heartbeat_at=datetime(2000, 1, 1, tzinfo=timezone.utc),
        )
        events: list[tuple[str, object]] = []

        class RecordingSession(FakeTaskSession):
            async def commit(self):
                events.append(("commit", job.attempts))

        session = RecordingSession(job)

        async def enqueue(*args, **kwargs):
            events.append(("enqueue", (args, kwargs)))

        with (
            patch("app.worker.tasks.SessionLocal", return_value=session),
            patch("app.worker.tasks.enqueue_extract_graph", new=enqueue),
        ):
            result = await recover_stale_jobs({})

        self.assertEqual(1, result["recovered"])
        self.assertEqual(["commit", "enqueue"], [event[0] for event in events])
        self.assertEqual(
            {
                "force": True,
                "force_recovery": True,
                "force_recovery_attempt": 2,
            },
            events[1][1][1],
        )

    async def test_stale_enqueue_failure_converges_pending_recovery_to_durable_failed(self) -> None:
        job = IngestJob(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            type="extract_graph",
            status="running",
            attempts=1,
            error="provider-first",
            heartbeat_at=datetime(2000, 1, 1, tzinfo=timezone.utc),
        )
        first = FakeTaskSession(job)
        second = FakeTaskSession(job)

        with (
            patch("app.worker.tasks.SessionLocal", side_effect=[first, second]),
            patch(
                "app.worker.tasks.enqueue_extract_graph",
                new=AsyncMock(side_effect=RuntimeError("redis-down")),
            ),
        ):
            result = await recover_stale_jobs({})

        self.assertEqual(0, result["recovered"])
        self.assertEqual("failed", job.status)
        self.assertTrue(job.retryable)
        self.assertEqual("provider-first", job.error)
        self.assertIsNone(job.started_at)


    async def test_demo_retry_attempt_commit_before_enqueue_changes_identity(self) -> None:
        document_id = uuid.uuid4()
        version = DocumentVersion(id=uuid.uuid4(), document_id=document_id, version_no=1)
        document = Document(
            id=document_id,
            knowledge_base_id=uuid.uuid4(),
            filename="demo.md",
            current_version_id=None,
        )
        job = IngestJob(
            id=uuid.uuid4(),
            document_id=document_id,
            document_version_id=version.id,
            type="ingest",
            status="failed",
            attempts=1,
            error="provider-first",
        )
        events: list[tuple[str, object]] = []

        class DemoSession:
            def __init__(self):
                self.scalar_calls = 0

            async def scalar(self, statement):
                self.scalar_calls += 1
                return version if self.scalar_calls == 1 else job

            async def get(self, model, object_id, **kwargs):
                if model is Document and object_id == document_id:
                    return document
                if model is IngestJob and object_id == job.id:
                    return job
                return None

            async def commit(self):
                events.append(("commit", job.attempts))

            async def rollback(self):
                events.append(("rollback", None))

        db = DemoSession()

        async def enqueue(*args, **kwargs):
            events.append(("enqueue", (args, kwargs)))

        with patch("app.services.demo_service.enqueue_ingest", new=enqueue):
            await _ensure_demo_document(
                db,
                knowledge_base_id=document.knowledge_base_id,
                actor_id=uuid.uuid4(),
                filename="demo.md",
                data=b"demo",
            )

        self.assertEqual(2, job.attempts)
        self.assertEqual("provider-first", job.error)
        self.assertIsNotNone(job.started_at)
        self.assertEqual(["commit", "enqueue"], [event[0] for event in events])
        self.assertEqual(
            {
                "force": True,
                "force_recovery": True,
                "force_recovery_attempt": 2,
            },
            events[1][1][1],
        )


class DemoRetryConcurrencyTest(unittest.IsolatedAsyncioTestCase):
    async def test_locked_bootstrap_rechecks_status_and_enqueues_at_most_once(self) -> None:
        document_id = uuid.uuid4()
        version = DocumentVersion(id=uuid.uuid4(), document_id=document_id, version_no=1)
        document = Document(
            id=document_id,
            knowledge_base_id=uuid.uuid4(),
            filename="demo.md",
            current_version_id=None,
        )
        job = IngestJob(
            id=uuid.uuid4(),
            document_id=document_id,
            document_version_id=version.id,
            type="ingest",
            status="failed",
            attempts=1,
            error="provider-first",
        )

        class DemoSession:
            def __init__(self):
                self.scalar_calls = 0

            async def scalar(self, statement):
                self.scalar_calls += 1
                return version if self.scalar_calls % 2 else job

            async def get(self, model, object_id, **kwargs):
                if model is Document and object_id == document_id:
                    return document
                if model is IngestJob and object_id == job.id:
                    return job
                return None

            async def commit(self):
                return None

            async def rollback(self):
                return None

        db = DemoSession()
        enqueue = AsyncMock()
        with patch("app.services.demo_service.enqueue_ingest", new=enqueue):
            await _ensure_demo_document(
                db,
                knowledge_base_id=document.knowledge_base_id,
                actor_id=uuid.uuid4(),
                filename="demo.md",
                data=b"demo",
            )
            await _ensure_demo_document(
                db,
                knowledge_base_id=document.knowledge_base_id,
                actor_id=uuid.uuid4(),
                filename="demo.md",
                data=b"demo",
            )

        enqueue.assert_awaited_once()
        self.assertEqual(2, job.attempts)
        self.assertEqual("pending", job.status)

    async def test_enqueue_failure_converges_pending_recovery_to_durable_failed(self) -> None:
        document_id = uuid.uuid4()
        version = DocumentVersion(id=uuid.uuid4(), document_id=document_id, version_no=1)
        document = Document(
            id=document_id,
            knowledge_base_id=uuid.uuid4(),
            filename="demo.md",
            current_version_id=None,
        )
        job = IngestJob(
            id=uuid.uuid4(),
            document_id=document_id,
            document_version_id=version.id,
            type="ingest",
            status="failed",
            attempts=1,
            error="provider-first",
        )

        class DemoSession:
            def __init__(self):
                self.scalar_calls = 0

            async def scalar(self, statement):
                self.scalar_calls += 1
                return version if self.scalar_calls == 1 else job

            async def get(self, model, object_id, **kwargs):
                if model is Document and object_id == document_id:
                    return document
                if model is IngestJob and object_id == job.id:
                    return job
                return None

            async def commit(self):
                return None

            async def rollback(self):
                return None

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        recovery_db = DemoSession()
        with (
            patch("app.services.demo_service.SessionLocal", return_value=recovery_db),
            patch(
                "app.services.demo_service.enqueue_ingest",
                new=AsyncMock(side_effect=RuntimeError("redis-down")),
            ),
        ):
            with self.assertRaises(RuntimeError):
                await _ensure_demo_document(
                    DemoSession(),
                    knowledge_base_id=document.knowledge_base_id,
                    actor_id=uuid.uuid4(),
                    filename="demo.md",
                    data=b"demo",
                )

        self.assertEqual("failed", job.status)
        self.assertTrue(job.retryable)
        self.assertEqual("provider-first", job.error)
        self.assertIsNone(job.started_at)


class ForceRecoveryOffsetTest(unittest.IsolatedAsyncioTestCase):
    async def test_force_enqueue_propagates_marker_without_deterministic_job_id(self) -> None:
        pool = SimpleNamespace(enqueue_job=AsyncMock())
        with patch("app.worker.queue.get_arq_pool", new=AsyncMock(return_value=pool)):
            await enqueue_ingest(
                "force-job",
                force=True,
                force_recovery=True,
                force_recovery_attempt=2,
            )

        pool.enqueue_job.assert_awaited_once_with(
            "ingest_document",
            "force-job",
            force_recovery=True,
            force_recovery_attempt=2,
        )

class WorkerProviderErrorLatchTest(unittest.IsolatedAsyncioTestCase):
    def _provider_patches(self, session, runner, ledger):
        return (
            patch("app.worker.tasks.SessionLocal", return_value=session),
            patch("app.worker.tasks.get_effective_settings", new=AsyncMock(return_value={})),
            patch(
                "app.worker.tasks.resolve_workspace_runtime_settings",
                new=AsyncMock(return_value=({}, {})),
            ),
            patch("app.worker.tasks.is_demo_knowledge_base", return_value=False),
            patch("app.worker.tasks._job_heartbeat", new=no_job_heartbeat),
            patch("app.worker.tasks.run_ingestion", new=runner),
            patch("app.observability.budget.reserve_model_cost", new=ledger.reserve),
            patch("app.observability.budget.settle_model_cost", new=ledger.settle),
        )

    async def test_ingest_outer_retry_preserves_first_error_across_job_try_1_2_3(self) -> None:
        workspace_id = uuid.uuid4()
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="worker.md",
            current_version_id=None,
        )
        version = DocumentVersion(id=uuid.uuid4(), document_id=document.id, version_no=1, scan_status="clean")
        job = IngestJob(
            id=uuid.uuid4(),
            document_id=document.id,
            document_version_id=version.id,
            type="ingest",
            status="pending",
            attempts=0,
        )
        kb = KnowledgeBase(id=document.knowledge_base_id, workspace_id=workspace_id, name="kb")
        session = AsyncWorkerSessionDouble(job, document=document, version=version, knowledge_base=kb)
        ledger = InMemoryProviderLedger()
        gateway = ProviderGateway()

        async def runner(db, target, **kwargs):
            del db, target, kwargs
            context = ProviderCallContext.current(purpose="embedding")
            await gateway.generate(
                FailingProvider(),
                context=context,
                runtime_settings={},
                provider="dev",
                model="dev-llm",
                messages=[],
                max_output_tokens=1,
                session_factory=lambda: None,
            )

        patches = self._provider_patches(session, runner, ledger)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            with self.assertRaises(Retry):
                await ingest_document({"job_try": 1}, str(job.id))
            with self.assertRaises(Retry):
                await ingest_document({"job_try": 2}, str(job.id))
            with self.assertRaises(RuntimeError):
                await ingest_document({"job_try": 3}, str(job.id))

        self.assertEqual(3, job.attempts)
        self.assertEqual("failed", job.status)
        self.assertFalse(job.retryable)
        self.assertEqual("provider-first", job.error)
        self.assertEqual(3, len(ledger.rows))
        self.assertEqual({"charged"}, {row["status"] for row in ledger.rows.values()})

    async def test_graph_outer_wrapper_delegate_records_job_scoped_identity_errors(self) -> None:
        await self.test_graph_outer_retry_preserves_first_error_across_job_try_1_2_3()

    async def test_graph_outer_retry_preserves_first_error_across_job_try_1_2_3(self) -> None:
        workspace_id = uuid.uuid4()
        kb = KnowledgeBase(id=uuid.uuid4(), workspace_id=workspace_id, name="kb")
        job = IngestJob(
            id=uuid.uuid4(),
            knowledge_base_id=kb.id,
            type="extract_graph",
            status="pending",
            attempts=0,
        )
        session = AsyncWorkerSessionDouble(job, knowledge_base=kb)
        ledger = InMemoryProviderLedger()
        gateway = ProviderGateway()

        async def graph_runner(db, knowledge_base_id, **kwargs):
            del db, knowledge_base_id, kwargs
            context = ProviderCallContext.current(purpose="graph")
            await gateway.generate(
                FailingProvider(),
                context=context,
                runtime_settings={},
                provider="dev",
                model="dev-llm",
                messages=[],
                max_output_tokens=1,
                session_factory=lambda: None,
            )

        patches = list(self._provider_patches(session, AsyncMock(), ledger))
        patches[5] = patch("app.worker.tasks.build_graph", new=graph_runner)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            with patch("app.worker.tasks.current_graph_source_fingerprint", new=AsyncMock(return_value=None)):
                with self.assertRaises(Retry):
                    await extract_graph({"job_try": 1}, str(job.id))
                with self.assertRaises(Retry):
                    await extract_graph({"job_try": 2}, str(job.id))
                with self.assertRaises(RuntimeError):
                    await extract_graph({"job_try": 3}, str(job.id))

        self.assertEqual(3, job.attempts)
        self.assertEqual("failed", job.status)
        self.assertFalse(job.retryable)
        self.assertEqual("provider-first", job.error)
        self.assertEqual(3, len(ledger.rows))
        self.assertEqual([], ledger.identity_errors)

    async def test_retry_then_success_clears_first_error_for_ingest_and_graph(self) -> None:
        event_patch = patch("app.services.evaluation_platform_service.record_evaluation_event", new=AsyncMock())
        event_patch.start()
        self.addCleanup(event_patch.stop)
        workspace_id = uuid.uuid4()
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="worker.md",
            current_version_id=None,
        )
        version = DocumentVersion(id=uuid.uuid4(), document_id=document.id, version_no=1, scan_status="clean")
        ingest_job = IngestJob(
            id=uuid.uuid4(),
            document_id=document.id,
            document_version_id=version.id,
            type="ingest",
            status="pending",
            attempts=0,
        )
        kb = KnowledgeBase(id=document.knowledge_base_id, workspace_id=workspace_id, name="kb")
        ingest_session = AsyncWorkerSessionDouble(
            ingest_job, document=document, version=version, knowledge_base=kb
        )
        ledger = InMemoryProviderLedger()
        gateway = ProviderGateway()
        calls = 0

        async def runner(db, target, **kwargs):
            nonlocal calls
            del db, target, kwargs
            calls += 1
            if calls == 1:
                context = ProviderCallContext.current(purpose="embedding")
                await gateway.generate(
                    FailingProvider(),
                    context=context,
                    runtime_settings={},
                    provider="dev",
                    model="dev-llm",
                    messages=[],
                    max_output_tokens=1,
                    session_factory=lambda: None,
                )
            return IngestionResult("indexed", 1)

        patches = self._provider_patches(ingest_session, runner, ledger)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            with self.assertRaises(Retry):
                await ingest_document({"job_try": 1}, str(ingest_job.id))
            result = await ingest_document({"job_try": 2}, str(ingest_job.id))

        self.assertEqual("completed", result["status"])
        self.assertIsNone(ingest_job.error)
        self.assertFalse(ingest_job.retryable)

        graph_job = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=kb.id, type="extract_graph", status="pending", attempts=0
        )
        graph_session = AsyncWorkerSessionDouble(graph_job, knowledge_base=kb)
        graph_calls = 0

        async def graph_runner(db, knowledge_base_id, **kwargs):
            nonlocal graph_calls
            del db, knowledge_base_id, kwargs
            graph_calls += 1
            if graph_calls == 1:
                context = ProviderCallContext.current(purpose="graph")
                await gateway.generate(
                    FailingProvider(),
                    context=context,
                    runtime_settings={},
                    provider="dev",
                    model="dev-llm",
                    messages=[],
                    max_output_tokens=1,
                    session_factory=lambda: None,
                )
            return {"chunks": 1, "entities": 0, "relations": 0}

        patches = list(self._provider_patches(graph_session, runner, ledger))
        patches[5] = patch("app.worker.tasks.build_graph", new=graph_runner)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            with patch("app.worker.tasks.current_graph_source_fingerprint", new=AsyncMock(return_value=None)):
                with self.assertRaises(Retry):
                    await extract_graph({"job_try": 1}, str(graph_job.id))
                result = await extract_graph({"job_try": 2}, str(graph_job.id))

        self.assertEqual("completed", result["status"])
        self.assertIsNone(graph_job.error)
        self.assertFalse(graph_job.retryable)

    async def test_first_worker_failure_precedes_later_provider_failure(self) -> None:
        document = Document(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="worker.md", current_version_id=None
        )
        version = DocumentVersion(id=uuid.uuid4(), document_id=document.id, version_no=1, scan_status="clean")
        job = IngestJob(
            id=uuid.uuid4(), type="ingest", status="pending", attempts=0, error=None,
        )
        kb = KnowledgeBase(id=document.knowledge_base_id, workspace_id=uuid.uuid4(), name="kb")
        session = AsyncWorkerSessionDouble(job, document=document, version=version, knowledge_base=kb)
        ledger = InMemoryProviderLedger()
        gateway = ProviderGateway()

        with (
            patch("app.worker.tasks.SessionLocal", return_value=session),
            patch("app.worker.tasks.resolve_workspace_runtime_settings", new=AsyncMock(return_value=({}, {}))),
            patch("app.worker.tasks.get_effective_settings", new=AsyncMock(return_value={})),
            patch("app.worker.tasks.is_demo_knowledge_base", return_value=False),
        ):
            first = await ingest_document({"job_try": 1}, str(job.id))
            self.assertEqual("failed", first["status"])
            job.document_id = document.id
            job.document_version_id = version.id

            async def runner(db, target, **kwargs):
                del db, target, kwargs
                context = ProviderCallContext.current(purpose="embedding")
                await gateway.generate(
                    FailingProvider(),
                    context=context,
                    runtime_settings={},
                    provider="dev",
                    model="dev-llm",
                    messages=[],
                    max_output_tokens=1,
                    session_factory=lambda: None,
                )

            with (
                patch("app.worker.tasks._job_heartbeat", new=no_job_heartbeat),
                patch("app.worker.tasks.run_ingestion", new=runner),
                patch("app.observability.budget.reserve_model_cost", new=ledger.reserve),
                patch("app.observability.budget.settle_model_cost", new=ledger.settle),
            ):
                with self.assertRaises(Retry):
                    await ingest_document({"job_try": 2}, str(job.id))

        self.assertEqual("document job is missing document or version identity", job.error)
        self.assertTrue(job.retryable)

    async def test_preflight_terminal_error_is_not_retryable_for_ingest_and_graph(self) -> None:
        ingest_job = IngestJob(id=uuid.uuid4(), type="ingest", status="pending", attempts=0)
        ingest_session = AsyncWorkerSessionDouble(ingest_job)
        with patch("app.worker.tasks.SessionLocal", return_value=ingest_session):
            result = await ingest_document({"job_try": 1}, str(ingest_job.id))
        self.assertEqual("failed", result["status"])
        self.assertFalse(ingest_job.retryable)

        graph_job = IngestJob(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            type="extract_graph",
            status="pending",
            attempts=0,
        )
        graph_session = AsyncWorkerSessionDouble(graph_job)
        with patch("app.worker.tasks.SessionLocal", return_value=graph_session):
            result = await extract_graph({"job_try": 1}, str(graph_job.id))
        self.assertEqual("failed", result["status"])
        self.assertFalse(graph_job.retryable)


class ProviderCallContextCleanupTest(unittest.IsolatedAsyncioTestCase):
    async def test_worker_paths_reset_contextvar_and_call_counts(self) -> None:
        document = Document(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="worker.md", current_version_id=None
        )
        version = DocumentVersion(id=uuid.uuid4(), document_id=document.id, version_no=1, scan_status="clean")
        kb = KnowledgeBase(id=document.knowledge_base_id, workspace_id=uuid.uuid4(), name="kb")
        ingest_job = IngestJob(
            id=uuid.uuid4(), document_id=document.id, document_version_id=version.id,
            type="ingest", status="pending", attempts=0,
        )
        ingest_session = AsyncWorkerSessionDouble(
            ingest_job, document=document, version=version, knowledge_base=kb
        )
        ledger = InMemoryProviderLedger()

        async def cancelled_ingest(db, target, **kwargs):
            del db, target, kwargs
            self.assertEqual(str(ingest_job.id), ProviderCallContext.current(purpose="embedding").request_id)
            raise asyncio.CancelledError()

        patches = WorkerProviderErrorLatchTest()._provider_patches(ingest_session, cancelled_ingest, ledger)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            with self.assertRaises(asyncio.CancelledError):
                await ingest_document({"job_try": 1}, str(ingest_job.id))

        self.assertEqual(CostAttribution(), current_cost_attribution())
        self.assertEqual(1, next_provider_call_sequence(logical_request_key="after-ingest", purpose="embedding"))

        graph_job = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=kb.id, type="extract_graph", status="pending", attempts=0
        )
        graph_session = AsyncWorkerSessionDouble(graph_job, knowledge_base=kb)

        async def cancelled_graph(db, knowledge_base_id, **kwargs):
            del db, knowledge_base_id, kwargs
            self.assertEqual(str(graph_job.id), ProviderCallContext.current(purpose="graph").request_id)
            raise asyncio.CancelledError()

        patches = list(WorkerProviderErrorLatchTest()._provider_patches(graph_session, AsyncMock(), ledger))
        patches[5] = patch("app.worker.tasks.build_graph", new=cancelled_graph)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            with patch("app.worker.tasks.current_graph_source_fingerprint", new=AsyncMock(return_value=None)):
                with self.assertRaises(asyncio.CancelledError):
                    await extract_graph({"job_try": 1}, str(graph_job.id))

        self.assertEqual(CostAttribution(), current_cost_attribution())
        self.assertEqual(1, next_provider_call_sequence(logical_request_key="after-graph", purpose="graph"))

    async def test_outer_base_exception_resets_contextvar_and_call_counts(self) -> None:
        class OuterFailure(BaseException):
            pass

        document = Document(
            id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="worker.md", current_version_id=None
        )
        version = DocumentVersion(id=uuid.uuid4(), document_id=document.id, version_no=1, scan_status="clean")
        kb = KnowledgeBase(id=document.knowledge_base_id, workspace_id=uuid.uuid4(), name="kb")
        ingest_job = IngestJob(
            id=uuid.uuid4(), document_id=document.id, document_version_id=version.id,
            type="ingest", status="pending", attempts=0,
        )
        ingest_session = AsyncWorkerSessionDouble(
            ingest_job, document=document, version=version, knowledge_base=kb
        )
        ledger = InMemoryProviderLedger()

        async def raising_ingest(db, target, **kwargs):
            del db, target, kwargs
            self.assertEqual(str(ingest_job.id), ProviderCallContext.current(purpose="embedding").request_id)
            raise OuterFailure()

        patches = WorkerProviderErrorLatchTest()._provider_patches(ingest_session, raising_ingest, ledger)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            with self.assertRaises(OuterFailure):
                await ingest_document({"job_try": 1}, str(ingest_job.id))

        self.assertEqual(CostAttribution(), current_cost_attribution())
        self.assertEqual(1, next_provider_call_sequence(logical_request_key="after-base-ingest", purpose="embedding"))

        graph_job = IngestJob(
            id=uuid.uuid4(), knowledge_base_id=kb.id, type="extract_graph", status="pending", attempts=0
        )
        graph_session = AsyncWorkerSessionDouble(graph_job, knowledge_base=kb)

        async def raising_graph(db, knowledge_base_id, **kwargs):
            del db, knowledge_base_id, kwargs
            self.assertEqual(str(graph_job.id), ProviderCallContext.current(purpose="graph").request_id)
            raise OuterFailure()

        patches = list(WorkerProviderErrorLatchTest()._provider_patches(graph_session, AsyncMock(), ledger))
        patches[5] = patch("app.worker.tasks.build_graph", new=raising_graph)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
            with patch("app.worker.tasks.current_graph_source_fingerprint", new=AsyncMock(return_value=None)):
                with self.assertRaises(OuterFailure):
                    await extract_graph({"job_try": 1}, str(graph_job.id))

        self.assertEqual(CostAttribution(), current_cost_attribution())
        self.assertEqual(1, next_provider_call_sequence(logical_request_key="after-base-graph", purpose="graph"))

class NewSettingsFlagsTest(unittest.TestCase):
    def test_new_flags_present_and_default_false(self) -> None:
        values = default_settings()
        self.assertIn("graph_auto_build", values)
        self.assertIn("enable_regenerate", values)
        self.assertFalse(values["graph_auto_build"])
        self.assertFalse(values["enable_regenerate"])


if __name__ == "__main__":
    unittest.main()
