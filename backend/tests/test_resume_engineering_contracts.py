"""Opt-in contracts against disposable PostgreSQL and Redis instances.

Model execution is replaced at the ingestion boundary; locks, transactions,
current-version SQL, the cost ledger and Redis commands use real services.
"""

from __future__ import annotations

import asyncio
import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from arq import Retry
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.chunk import Chunk
from app.models.conversation import Citation, Conversation, Message
from app.models.document import Document, DocumentVersion
from app.models.ingest_job import IngestJob
from app.models.knowledge_base import KnowledgeBase
from app.models.model_cost import ModelCostBucket, ModelCostEntry
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceAiPolicy
from app.observability.budget import (
    expire_stale_reservations,
    reserve_model_cost,
    settle_model_cost,
)
from app.services.chat_event_buffer import (
    ChatEventBuffer,
    StreamAccessDenied,
    StreamResumeUnavailable,
)
from app.worker.tasks import ingest_document


DATABASE_URL = os.environ.get("TEST_POSTGRES_DATABASE_URL", "")
REDIS_URL = os.environ.get("TEST_REDIS_URL", "")


@unittest.skipUnless(DATABASE_URL, "TEST_POSTGRES_DATABASE_URL is not configured")
class ResumePostgresContractsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        name = DATABASE_URL.rsplit("/", 1)[-1].split("?", 1)[0]
        if "test" not in name.casefold():
            self.skipTest("requires a migrated disposable test database")
        self.engine = create_async_engine(DATABASE_URL, pool_size=5, max_overflow=0)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def _version_fixture(self):
        async with self.sessions() as db:
            user = User(
                email=f"resume-contract-{uuid.uuid4()}@example.com",
                hashed_password="synthetic-unused",
                display_name="Synthetic contract user",
                role="user",
            )
            db.add(user)
            await db.flush()
            workspace = Workspace(name="Version contract", owner_id=user.id)
            db.add(workspace)
            await db.flush()
            db.add(WorkspaceAiPolicy(workspace_id=workspace.id))
            kb = KnowledgeBase(workspace_id=workspace.id, name="Version contract")
            db.add(kb)
            await db.flush()
            document = Document(
                knowledge_base_id=kb.id, filename="synthetic-policy.md", status="indexed"
            )
            db.add(document)
            await db.flush()
            versions = [
                DocumentVersion(
                    document_id=document.id,
                    version_no=number,
                    file_path="/synthetic-not-read/policy.md",
                    is_current=number == 1,
                    scan_status="clean",
                )
                for number in (1, 2, 3)
            ]
            db.add_all(versions)
            await db.flush()
            document.current_version_id = versions[0].id
            chunks = [
                Chunk(
                    document_id=document.id,
                    document_version_id=version.id,
                    knowledge_base_id=kb.id,
                    content=f"Synthetic policy v{version.version_no}",
                )
                for version in versions
            ]
            jobs = [
                IngestJob(
                    document_id=document.id,
                    document_version_id=version.id,
                    type="ingest",
                    status="pending",
                )
                for version in versions[1:]
            ]
            conversation = Conversation(workspace_id=workspace.id, user_id=user.id)
            db.add_all([*chunks, *jobs, conversation])
            await db.flush()
            message = Message(
                conversation_id=conversation.id, role="assistant", content="Historical answer [1]"
            )
            db.add(message)
            await db.flush()
            citation = Citation(
                message_id=message.id,
                chunk_id=chunks[0].id,
                snippet=chunks[0].content,
                source_document_id=document.id,
                source_document_version_id=versions[0].id,
                source_version_no=1,
            )
            db.add(citation)
            await db.commit()
            return document, versions, jobs, citation

    async def _assert_current(self, document_id, version_id, citation_id) -> None:
        async with self.sessions() as db:
            document = await db.get(Document, document_id)
            self.assertEqual(version_id, document.current_version_id)
            current_ids = list(await db.scalars(
                select(DocumentVersion.id).where(
                    DocumentVersion.document_id == document_id,
                    DocumentVersion.is_current.is_(True),
                )
            ))
            self.assertEqual([version_id], current_ids)
            visible = list(await db.scalars(
                select(Chunk.document_version_id)
                .join(Document, Document.id == Chunk.document_id)
                .where(Document.id == document_id, Chunk.document_version_id == Document.current_version_id)
            ))
            self.assertEqual([version_id], visible)
            citation = await db.get(Citation, citation_id)
            self.assertEqual("Synthetic policy v1", citation.snippet)
            self.assertEqual(1, citation.source_version_no)
            self.assertIsNotNone(await db.get(Chunk, citation.chunk_id))

    async def test_late_v2_cannot_replace_v3_after_loading_an_old_orm_identity(self) -> None:
        document, versions, jobs, citation = await self._version_fixture()
        v2_started = asyncio.Event()
        release_v2 = asyncio.Event()

        async def ingestion(db, loaded_document, *, version_id, **kwargs):
            # Both real sessions loaded v1 before either promotion. Keep that
            # ORM identity alive while the other worker commits v3.
            self.assertEqual(versions[0].id, loaded_document.current_version_id)
            if version_id == versions[1].id:
                v2_started.set()
                await release_v2.wait()
            return 1

        with (
            patch("app.worker.tasks.SessionLocal", self.sessions),
            patch("app.worker.tasks.run_ingestion", side_effect=ingestion),
        ):
            older = asyncio.create_task(ingest_document({"job_try": 1}, str(jobs[0].id)))
            try:
                await asyncio.wait_for(v2_started.wait(), timeout=3)
                newer = await asyncio.wait_for(
                    ingest_document({"job_try": 1}, str(jobs[1].id)), timeout=3
                )
                self.assertEqual("completed", newer["status"])
                await self._assert_current(document.id, versions[2].id, citation.id)
                release_v2.set()
                result = await asyncio.wait_for(older, timeout=3)
                self.assertEqual("completed", result["status"])
            finally:
                release_v2.set()
                if not older.done():
                    older.cancel()
                await asyncio.gather(older, return_exceptions=True)
        await self._assert_current(document.id, versions[2].id, citation.id)
        async with self.sessions() as db:
            self.assertEqual(
                ["completed", "completed"],
                [(await db.get(IngestJob, job.id)).status for job in jobs],
            )

    async def test_failed_promotion_flush_rolls_back_pointer_and_keeps_citation(self) -> None:
        document, versions, jobs, citation = await self._version_fixture()
        target_job_id = jobs[0].id

        class FailOnceAfterFlush(AsyncSession):
            failed = False

            async def commit(self):
                terminal = any(
                    isinstance(obj, IngestJob)
                    and obj.id == target_job_id
                    and obj.status == "completed"
                    for obj in self.identity_map.values()
                )
                if terminal and not self.failed:
                    self.failed = True
                    await self.flush()  # Real SQL writes, then a failure before COMMIT.
                    raise RuntimeError("synthetic promotion commit failure")
                return await super().commit()

        failing_sessions = async_sessionmaker(
            self.engine, class_=FailOnceAfterFlush, expire_on_commit=False
        )
        with (
            patch("app.worker.tasks.SessionLocal", failing_sessions),
            patch("app.worker.tasks.run_ingestion", return_value=1),
        ):
            with self.assertRaises(Retry):
                await ingest_document({"job_try": 1}, str(target_job_id))
        await self._assert_current(document.id, versions[0].id, citation.id)
        async with self.sessions() as db:
            job = await db.get(IngestJob, target_job_id)
            self.assertEqual("failed", job.status)
            self.assertTrue(job.retryable)

    async def test_concurrent_duplicate_settlement_spends_only_once(self) -> None:
        now = datetime(2002, 2, 3, 4, tzinfo=timezone.utc)
        reservation = await reserve_model_cost(
            runtime_settings={
                "llm_pricing_mode": "custom",
                "llm_input_cost_per_million": 1,
                "llm_output_cost_per_million": 1,
            },
            purpose="chat", provider="openai", model="synthetic-ledger-only",
            payload={"messages": []}, max_output_tokens=1000,
            provider_call_id=uuid.uuid4(), reservation_id=uuid.uuid4(),
            now=now, session_factory=self.sessions,
        )
        async with self.sessions() as db:
            bucket = await db.get(ModelCostBucket, reservation.budget_date)
            spent_before, reserved_before = bucket.spent_cost, bucket.reserved_cost
        results = await asyncio.gather(*[
            settle_model_cost(
                reservation, token_in=100, token_out=50, now=now,
                session_factory=self.sessions,
            ) for _ in range(2)
        ])
        self.assertEqual(1, results.count(None))
        async with self.sessions() as db:
            entry = await db.get(ModelCostEntry, reservation.entry_id)
            bucket = await db.get(ModelCostBucket, reservation.budget_date)
            self.assertEqual("settled", entry.status)
            self.assertEqual(Decimal("0.00015"), entry.actual_cost)
            self.assertEqual(entry.actual_cost, bucket.spent_cost - spent_before)
            self.assertEqual(reservation.reserved_cost, reserved_before - bucket.reserved_cost)

    async def test_next_day_sweep_conservatively_charges_old_reservation_once(self) -> None:
        now = datetime(2002, 3, 4, 15, 59, tzinfo=timezone.utc)
        reservation = await reserve_model_cost(
            runtime_settings={
                "llm_pricing_mode": "custom",
                "llm_input_cost_per_million": 1,
                "llm_output_cost_per_million": 1,
            },
            purpose="chat", provider="openai", model="synthetic-ledger-only",
            payload={"messages": []}, max_output_tokens=1000,
            provider_call_id=uuid.uuid4(), reservation_id=uuid.uuid4(),
            now=now, session_factory=self.sessions,
        )
        async with self.sessions() as db:
            bucket = await db.get(ModelCostBucket, reservation.budget_date)
            spent_before = bucket.spent_cost
        next_day = now + timedelta(days=1)
        for _ in range(2):
            await expire_stale_reservations(now=next_day, session_factory=self.sessions)
        late_settlement = await settle_model_cost(
            reservation, token_in=1, token_out=1, now=next_day, session_factory=self.sessions
        )
        self.assertIsNone(late_settlement)
        async with self.sessions() as db:
            entry = await db.get(ModelCostEntry, reservation.entry_id)
            bucket = await db.get(ModelCostBucket, reservation.budget_date)
            self.assertEqual("charged", entry.status)
            self.assertEqual("reservation_expired", entry.charge_reason)
            self.assertEqual(reservation.reserved_cost, bucket.spent_cost - spent_before)
            self.assertEqual(Decimal(0), bucket.reserved_cost)


@unittest.skipUnless(REDIS_URL, "TEST_REDIS_URL is not configured")
class ResumeRedisContractsTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_redis_replay_dedup_identity_and_lost_buffer(self) -> None:
        redis = Redis.from_url(REDIS_URL, decode_responses=True)
        first = ChatEventBuffer(redis=redis, ttl_seconds=60, poll_seconds=0.05)
        second = ChatEventBuffer(redis=redis, ttl_seconds=60, poll_seconds=0.05)
        user_id, workspace_id = uuid.uuid4(), uuid.uuid4()
        logical_key = str(uuid.uuid4())
        release = asyncio.Event()
        started = 0
        owned_keys = []

        async def source():
            nonlocal started
            started += 1
            yield {"type": "started"}
            await release.wait()
            yield {"type": "delta", "delta": "synthetic", "provisional": True}
            yield {"type": "done"}

        try:
            self.assertTrue(await redis.ping())
            kwargs = dict(
                user_id=user_id, workspace_id=workspace_id, demo_session_id="synthetic-sid",
                source_factory=lambda _turn_id: source(), idempotency_key=logical_key,
            )
            turn_id, events = await first.start(**kwargs)
            owned_keys = [first._events_key(turn_id), first._meta_key(turn_id),
                          first._cancel_key(turn_id), first._idempotency_cache_key(
                              idempotency_key=logical_key, user_id=user_id,
                              workspace_id=workspace_id, demo_session_id="synthetic-sid",
                          )]
            same_id, duplicate = await second.start(**kwargs)
            self.assertEqual(turn_id, same_id)
            self.assertEqual(1, (await asyncio.wait_for(anext(events), 3))["sequence"])
            self.assertEqual(1, (await asyncio.wait_for(anext(duplicate), 3))["sequence"])
            await events.aclose()  # Disconnect subscriber; keep one producer alive.
            release.set()
            remaining = [event async for event in duplicate]
            self.assertEqual([2, 3], [event["sequence"] for event in remaining])
            self.assertEqual(1, started)
            replay_kwargs = dict(
                turn_id=turn_id, after_sequence=1, user_id=user_id,
                workspace_id=workspace_id, demo_session_id="synthetic-sid",
            )
            replay = [event async for event in second.subscribe(**replay_kwargs)]
            self.assertEqual([2, 3], [event["sequence"] for event in replay])
            self.assertEqual([f"{turn_id}:2", f"{turn_id}:3"],
                             [event["event_id"] for event in replay])
            self.assertGreater(await redis.ttl(first._events_key(turn_id)), 0)
            with self.assertRaises(StreamAccessDenied):
                await anext(second.subscribe(**{**replay_kwargs, "demo_session_id": "other-sid"}))
            await redis.delete(first._events_key(turn_id), first._meta_key(turn_id))
            with self.assertRaises(StreamResumeUnavailable):
                await anext(second.subscribe(**replay_kwargs))
        finally:
            release.set()
            await first.close()
            await second.close()
            if owned_keys:
                await redis.delete(*owned_keys)
            await redis.aclose()
