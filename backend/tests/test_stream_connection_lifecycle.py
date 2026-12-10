"""Streaming transaction contracts against an opt-in disposable PostgreSQL."""

import asyncio
import json
import os
import unittest
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from anyio import CancelScope
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1 import assistant as assistant_api
from app.api.v1 import chat as chat_api
from app.api.v1 import documents as documents_api
from app.api.v1 import eval as eval_api
from app.api.v1 import knowledge_bases as knowledge_bases_api
from app.api.v1 import retrieval_debug as retrieval_debug_api
from app.api.v1.agent_runs import create_agent_run
from app.agent.tools import AgentPlan, AgentPlanStep
from app.assistant.intent_router import RouteDecision
from app.deps import AuthContext
from app.models.agent import AgentRun, Approval
from app.models.chat_turn_lease import ChatTurnLease
from app.models.conversation import Conversation, Message
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.agent import AgentRunRequest
from app.schemas.assistant import AssistantTurnRequest
from app.schemas.chat import ChatRequest
from app.schemas.eval import EvalRunRequest
from app.schemas.retrieval import RetrievalDebugRequest
from app.services import agent_run_service, chat_service
from app.services.chat_event_buffer import ChatEventBuffer
from app.services.chat_turn_coordinator import (
    ChatTurnCoordinator,
    ChatTurnRequest,
    default_chat_turn_dependencies,
)


DATABASE_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "")


def _payload(frame: str) -> dict:
    return json.loads(
        next(line[5:].strip() for line in frame.splitlines() if line.startswith("data:"))
    )


@unittest.skipUnless(DATABASE_URL, "TEST_POSTGRES_DATABASE_URL is not configured")
class StreamConnectionLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        url = make_url(DATABASE_URL)
        if "test" not in (url.database or "").casefold():
            self.skipTest("requires a disposable test database")
        self.engine = create_async_engine(
            DATABASE_URL, pool_size=1, max_overflow=0, pool_timeout=0.2
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        for target in (
            "app.db.SessionLocal",
            "app.services.chat_service.SessionLocal",
            "app.services.agent_run_service.SessionLocal",
        ):
            patcher = patch(target, self.sessions)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user = User(
            email=f"stream-pool-{uuid.uuid4()}@example.com",
            hashed_password="fixture-not-used",
            role="admin",
            is_active=True,
            daily_budget_override=5,
        )
        async with self.sessions() as db:
            db.add(self.user)
            await db.flush()
            self.workspace = Workspace(
                name="Stream connection fixture", owner_id=self.user.id, workspace_type="team"
            )
            db.add(self.workspace)
            await db.flush()
            self.kb = KnowledgeBase(
                workspace_id=self.workspace.id, name="Fixture KB", embedding_model="dev"
            )
            db.add(self.kb)
            await db.commit()
        redis = SimpleNamespace(
            set=AsyncMock(return_value=True),
            rpush=AsyncMock(return_value=1),
            expire=AsyncMock(return_value=True),
            exists=AsyncMock(return_value=0),
        )
        self.buffer = ChatEventBuffer(redis=redis, ttl_seconds=60, poll_seconds=0.05)
        self.addAsyncCleanup(self.buffer.close)
        for target in (
            "app.api.v1.chat.chat_event_buffer",
            "app.api.v1.assistant.chat_event_buffer",
        ):
            patcher = patch(target, self.buffer)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _context(self, db) -> AuthContext:
        user = await db.get(User, self.user.id)
        return AuthContext(
            user=user, demo_session_id=None, expires_at=datetime.max.replace(tzinfo=timezone.utc)
        )

    async def _probe_connection(self) -> None:
        async with self.sessions() as db:
            self.assertEqual(1, await db.scalar(text("SELECT 1")))

    def _agent_coordinator(self, *, budget_state="primary", load_memories=None):
        async def load_settings(db):
            await db.execute(text("SELECT 1"))
            return {}

        async def plan(*args, **kwargs):
            await self._probe_connection()
            return AgentPlan(
                steps=[AgentPlanStep(tool="search_knowledge", arguments={"query": "fixture"})]
            )

        coordinator = agent_run_service.default_agent_run_coordinator()
        coordinator.dependencies = replace(
            coordinator.dependencies,
            get_settings=load_settings,
            resolve_settings=AsyncMock(return_value=({}, {"state": budget_state})),
            load_memories=load_memories or AsyncMock(return_value=[]),
            planner=plan,
        )
        return coordinator

    async def _assert_no_task_state(self) -> None:
        async with self.sessions() as db:
            self.assertIsNone(
                await db.scalar(select(Conversation.id).where(Conversation.user_id == self.user.id))
            )
            self.assertIsNone(
                await db.scalar(select(AgentRun.id).where(AgentRun.user_id == self.user.id))
            )

    async def test_chat_first_event_resume_and_cancel_leave_connection_available(self) -> None:
        next_event = asyncio.Event()
        next_published = asyncio.Event()
        closed = asyncio.Event()

        async def stream_turn(request):
            try:
                await request.db.execute(text("SELECT 1"))
                await request.db.commit()
                yield {"type": "started"}
                await next_event.wait()
                yield {"type": "phase", "stage": "model_wait"}
                next_published.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        with patch.object(chat_api.chat_turn_coordinator, "stream_turn", new=stream_turn):
            async with self.sessions() as request_db:
                context = await self._context(request_db)
                response = await chat_api.chat(
                    self.kb.id, ChatRequest(question="fixture"), context=context, db=request_db
                )
                first = _payload(await anext(response.body_iterator))
                self.assertEqual(0, self.engine.pool.checkedout())
                await self._probe_connection()
                await response.body_iterator.aclose()
                self.assertFalse(closed.is_set(), "disconnect must preserve the resumable producer")

            next_event.set()
            await asyncio.wait_for(next_published.wait(), timeout=1)
            async with self.sessions() as request_db:
                context = await self._context(request_db)
                response = await chat_api.workspace_chat(
                    self.workspace.id,
                    ChatRequest(question="fixture"),
                    context=context,
                    db=request_db,
                    last_event_id=first["event_id"],
                )
                replay = _payload(await anext(response.body_iterator))
                self.assertEqual("phase", replay["type"])
                self.assertEqual(0, self.engine.pool.checkedout())
                await self._probe_connection()
                await self.buffer.cancel(
                    turn_id=uuid.UUID(first["turn_id"]),
                    user_id=self.user.id,
                    demo_session_id=None,
                )
                terminal = [_payload(frame) async for frame in response.body_iterator]
                self.assertEqual("generation_cancelled", terminal[-1]["code"])
            self.assertTrue(closed.is_set())
            self.assertEqual(0, self.engine.pool.checkedout())

    async def test_assistant_releases_request_connection_before_routing(self) -> None:
        finish = asyncio.Event()

        async def assistant_events(db, *args, **kwargs):
            await db.execute(text("SELECT 1"))
            await db.commit()
            yield {"type": "route_decided", "route": "answer"}
            await finish.wait()
            yield {"type": "done"}

        with patch.object(assistant_api, "_assistant_events", new=assistant_events):
            async with self.sessions() as request_db:
                response = await assistant_api.assistant_turn(
                    self.workspace.id,
                    AssistantTurnRequest(input="fixture"),
                    context=await self._context(request_db),
                    db=request_db,
                )
                first = _payload(await anext(response.body_iterator))
                self.assertEqual("route_decided", first["type"])
                self.assertEqual(0, self.engine.pool.checkedout())
                await self._probe_connection()
                finish.set()
                frames = [_payload(frame) async for frame in response.body_iterator]
                self.assertEqual("done", frames[-1]["type"])

    async def test_existing_conversation_lease_and_cancel_use_one_connection(self) -> None:
        async with self.sessions() as db:
            conversation = await chat_service.get_or_create_conversation(
                db,
                workspace_id=self.workspace.id,
                kb_ids=[self.kb.id],
                user=self.user,
                conversation_id=None,
                question="fixture",
            )
            await db.commit()
        dependencies = default_chat_turn_dependencies(SimpleNamespace())
        coordinator = ChatTurnCoordinator(dependencies)
        for _ in range(2):
            async with self.sessions() as db:
                events = coordinator.stream_turn(
                    ChatTurnRequest(
                        db=db,
                        kb_ids=[self.kb.id],
                        workspace_id=self.workspace.id,
                        user=self.user,
                        payload=ChatRequest(question="fixture", conversation_id=conversation.id),
                    )
                )
                try:
                    self.assertEqual("started", (await anext(events))["type"])
                    await self._probe_connection()
                finally:
                    await events.aclose()
            self.assertEqual(0, self.engine.pool.checkedout())
        async with self.sessions() as db:
            messages = list(
                await db.scalars(select(Message).where(Message.conversation_id == conversation.id))
            )
        self.assertEqual(2, sum(message.role == "user" for message in messages))
        self.assertEqual(
            2, sum(message.verification_reason == "generation_cancelled" for message in messages)
        )

    async def test_agent_preflight_and_planner_use_one_connection(self) -> None:
        coordinator = self._agent_coordinator()
        with (
            patch("app.api.v1.agent_runs.default_agent_run_coordinator", return_value=coordinator),
            patch("app.services.agent_run_service.retrieve_many", new=AsyncMock(return_value=[])),
        ):
            async with self.sessions() as db:
                response = await create_agent_run(
                    self.kb.id,
                    AgentRunRequest(question="fixture"),
                    context=await self._context(db),
                    db=db,
                )
                events = [_payload(frame) async for frame in response.body_iterator]
                self.assertEqual("done", events[-1]["type"])
                self.assertEqual("completed", events[-1]["status"])
            self.assertEqual(0, self.engine.pool.checkedout())
        async with self.sessions() as db:
            run = await db.scalar(select(AgentRun).where(AgentRun.user_id == self.user.id))
            self.assertIsNotNone(run.source_conversation_id)
            self.assertIsNotNone(await db.get(Conversation, run.source_conversation_id))

    async def test_user_budget_refusal_creates_no_chat_or_task_state(self) -> None:
        async with self.sessions() as db:
            user = await db.get(User, self.user.id)
            user.daily_budget_override = 0
            await db.commit()
        coordinator = self._agent_coordinator()
        with (
            patch("app.api.v1.agent_runs.default_agent_run_coordinator", return_value=coordinator),
            patch("app.api.v1.assistant.default_agent_run_coordinator", return_value=coordinator),
        ):
            async with self.sessions() as db:
                with self.assertRaises(HTTPException) as caught:
                    await create_agent_run(
                        self.kb.id,
                        AgentRunRequest(question="fixture"),
                        context=await self._context(db),
                        db=db,
                    )
                self.assertEqual(429, caught.exception.status_code)
                self.assertEqual("user_budget_exhausted", caught.exception.detail)
            await self._assert_no_task_state()

            async with self.sessions() as db:
                context = await self._context(db)
                events = [
                    event
                    async for event in assistant_api._task_events(
                        db,
                        self.workspace.id,
                        context.user,
                        AssistantTurnRequest(
                            input="fixture", handling="task", knowledge_base_ids=[self.kb.id]
                        ),
                        RouteDecision(route="task", reason="fixture", requires_write=False),
                    )
                ]
                self.assertEqual("user_budget_exhausted", events[-1]["code"])
            await self._assert_no_task_state()

            async with self.sessions() as db:
                response = await chat_api.chat(
                    self.kb.id,
                    ChatRequest(question="fixture"),
                    context=await self._context(db),
                    db=db,
                )
                events = [_payload(frame) async for frame in response.body_iterator]
                self.assertEqual("user_budget_exhausted", events[-1]["code"])
            await self._assert_no_task_state()

    async def test_agent_disconnect_releases_query_and_persists_cancelled_timeline(self) -> None:
        reading = asyncio.Event()
        stopped = asyncio.Event()
        scheduled = asyncio.Event()
        cleanup_tasks = []

        async def blocked_retrieve_many(db, *args, **kwargs):
            await db.execute(text("SELECT 1"))
            reading.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        coordinator = self._agent_coordinator()
        schedule_cleanup = coordinator._schedule_disconnect_cleanup

        def track_cleanup(**kwargs):
            task = schedule_cleanup(**kwargs)
            cleanup_tasks.append(task)
            scheduled.set()
            return task

        with (
            patch("app.api.v1.agent_runs.default_agent_run_coordinator", return_value=coordinator),
            patch("app.services.agent_run_service.retrieve_many", new=blocked_retrieve_many),
            patch.object(coordinator, "_schedule_disconnect_cleanup", new=track_cleanup),
        ):
            async with self.sessions() as db:
                response = await create_agent_run(
                    self.kb.id,
                    AgentRunRequest(question="fixture"),
                    context=await self._context(db),
                    db=db,
                )
                first = _payload(await anext(response.body_iterator))
                try:
                    await asyncio.wait_for(reading.wait(), timeout=1)
                    await response.body_iterator.aclose()
                    await asyncio.wait_for(stopped.wait(), timeout=1)
                    await asyncio.wait_for(scheduled.wait(), timeout=1)
                    await asyncio.wait_for(asyncio.gather(*cleanup_tasks), timeout=1)
                    await self._probe_connection()
                finally:
                    await response.body_iterator.aclose()
            async with self.sessions() as db:
                run = await db.get(AgentRun, uuid.UUID(first["run_id"]))
                message = await db.scalar(select(Message).where(Message.agent_run_id == run.id))
                self.assertEqual("cancelled", run.status)
                self.assertEqual("任务已停止。", message.content)

    async def test_workspace_budget_refusal_creates_no_task_state(self) -> None:
        coordinator = self._agent_coordinator(budget_state="circuit_open")
        with patch("app.api.v1.agent_runs.default_agent_run_coordinator", return_value=coordinator):
            async with self.sessions() as db:
                with self.assertRaises(HTTPException) as caught:
                    await create_agent_run(
                        self.kb.id,
                        AgentRunRequest(question="fixture"),
                        context=await self._context(db),
                        db=db,
                    )
                self.assertEqual(429, caught.exception.status_code)
                self.assertEqual("workspace_budget_circuit_open", caught.exception.detail)
        await self._assert_no_task_state()

    async def test_memory_read_rollback_preserves_late_conversation_creation(self) -> None:
        async def failed_memory_read(db, **kwargs):
            await db.execute(text("SELECT 1"))
            raise RuntimeError("fixture memory failure")

        coordinator = self._agent_coordinator(load_memories=failed_memory_read)
        with (
            patch("app.api.v1.agent_runs.default_agent_run_coordinator", return_value=coordinator),
            patch("app.services.agent_run_service.retrieve_many", new=AsyncMock(return_value=[])),
        ):
            async with self.sessions() as db:
                response = await create_agent_run(
                    self.kb.id,
                    AgentRunRequest(question="fixture"),
                    context=await self._context(db),
                    db=db,
                )
                events = [_payload(frame) async for frame in response.body_iterator]
                self.assertEqual("completed", events[-1]["status"])
            await self._probe_connection()
        async with self.sessions() as db:
            run = await db.scalar(select(AgentRun).where(AgentRun.user_id == self.user.id))
            self.assertIsNotNone(await db.get(Conversation, run.source_conversation_id))

    async def test_early_cancel_releases_read_connection_before_lease_cleanup(self) -> None:
        reading = asyncio.Event()

        async def blocked_history(db, conversation_id):
            await db.execute(text("SELECT 1"))
            reading.set()
            await asyncio.Event().wait()

        coordinator = ChatTurnCoordinator(
            replace(default_chat_turn_dependencies(SimpleNamespace()), load_history=blocked_history)
        )
        async with self.sessions() as db:
            events = coordinator.stream_turn(
                ChatTurnRequest(
                    db=db,
                    kb_ids=[self.kb.id],
                    workspace_id=self.workspace.id,
                    user=self.user,
                    payload=ChatRequest(question="fixture"),
                )
            )
            first = asyncio.create_task(anext(events))
            try:
                await asyncio.wait_for(reading.wait(), timeout=1)
                self.assertEqual(1, self.engine.pool.checkedout())
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                self.assertEqual(0, self.engine.pool.checkedout())
                await self._probe_connection()
            finally:
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
                await events.aclose()
        async with self.sessions() as db:
            lease = await db.scalar(
                select(ChatTurnLease).join(Conversation).where(Conversation.user_id == self.user.id)
            )
            self.assertLessEqual(lease.expires_at, datetime.now(timezone.utc))

    async def test_assistant_scope_read_finishes_before_answer_budget_preflight(self) -> None:
        coordinator = ChatTurnCoordinator(default_chat_turn_dependencies(SimpleNamespace()))
        with patch.object(assistant_api, "chat_turn_coordinator", coordinator):
            async with self.sessions() as db:
                events = assistant_api._answer_events(
                    db,
                    self.workspace.id,
                    self.user,
                    AssistantTurnRequest(
                        input="fixture", handling="answer", knowledge_base_ids=[self.kb.id]
                    ),
                )
                try:
                    self.assertEqual("started", (await anext(events))["type"])
                    await self._probe_connection()
                finally:
                    await events.aclose()
            self.assertEqual(0, self.engine.pool.checkedout())

    async def test_other_budget_entrypoints_allow_owned_preflight_session(self) -> None:
        async with self.sessions() as db:
            context = await self._context(db)
            await documents_api._ensure_can_start_job(db, context.user)
            await self._probe_connection()
        with patch.object(
            knowledge_bases_api,
            "create_and_enqueue_graph_job",
            new=AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), True)),
        ):
            async with self.sessions() as db:
                context = await self._context(db)
                result = await knowledge_bases_api.build_graph_endpoint(
                    self.kb.id, user=context.user, db=db
                )
                self.assertEqual("queued", result["status"])

        runtime = AsyncMock(return_value=({}, {"state": "primary"}))
        with (
            patch.object(eval_api, "resolve_workspace_runtime_settings", new=runtime),
            patch.object(eval_api, "get_effective_settings", new=AsyncMock(return_value={})),
            patch.object(eval_api, "run_eval", new=AsyncMock(return_value="fixture-result")),
        ):
            async with self.sessions() as db:
                context = await self._context(db)
                result = await eval_api.run_eval_endpoint(
                    self.kb.id, EvalRunRequest(), user=context.user, db=db
                )
                self.assertEqual("fixture-result", result)

        async def retrieve(*args, **kwargs):
            await self._probe_connection()
            return []

        with (
            patch.object(retrieval_debug_api, "resolve_workspace_runtime_settings", new=runtime),
            patch.object(
                retrieval_debug_api, "get_effective_settings", new=AsyncMock(return_value={})
            ),
            patch.object(retrieval_debug_api, "retrieve", new=retrieve),
        ):
            async with self.sessions() as db:
                result = await retrieval_debug_api.retrieval_debug(
                    self.kb.id,
                    RetrievalDebugRequest(query="fixture"),
                    context=await self._context(db),
                    db=db,
                )
                self.assertEqual([], result)

    async def test_approval_preflight_preserves_kb_lock_until_execution_lease(self) -> None:
        contender = create_async_engine(DATABASE_URL, pool_size=1, max_overflow=0)
        self.addAsyncCleanup(contender.dispose)
        run = AgentRun(
            id=uuid.uuid4(),
            knowledge_base_id=self.kb.id,
            workspace_id=self.workspace.id,
            user_id=self.user.id,
            execution_mode="normal",
            status="awaiting_approval",
            steps=[],
            approvals=[],
        )
        approval = Approval(
            id=uuid.uuid4(),
            status="pending",
            approver_id=self.user.id,
            requester_id=self.user.id,
            self_approval=True,
        )
        run.approvals.append(approval)
        order: list[str] = []

        async with self.sessions() as db:
            await db.execute(text("SELECT 1"))

            async def ensure_write_access():
                order.append("permission")
                async with contender.connect() as connection:
                    with self.assertRaises(DBAPIError) as caught:
                        await connection.execute(
                            select(KnowledgeBase.id)
                            .where(KnowledgeBase.id == self.kb.id)
                            .with_for_update(nowait=True)
                        )
                    self.assertEqual("55P03", caught.exception.orig.sqlstate)

            async def execute(*args, **kwargs):
                order.append("execution_lease")
                await db.commit()
                await self._probe_connection()
                return run

            with patch("app.services.agent_run_service.approve_agent_run", new=execute):
                await self._agent_coordinator().approve(
                    db,
                    run=run,
                    approval_id=approval.id,
                    actor_id=self.user.id,
                    decision="approved",
                    ensure_write_access=ensure_write_access,
                )
        self.assertEqual(["permission", "execution_lease"], order)

    async def test_chat_rollback_error_still_releases_turn_for_retry(self) -> None:
        reading = asyncio.Event()
        conversation_ids = []
        dependencies = default_chat_turn_dependencies(SimpleNamespace())

        async def blocked_history(db, conversation_id):
            conversation_ids.append(conversation_id)
            await db.execute(text("SELECT 1"))
            reading.set()
            await asyncio.Event().wait()

        coordinator = ChatTurnCoordinator(replace(dependencies, load_history=blocked_history))
        async with self.sessions() as db:
            original_rollback = db.rollback

            async def rollback_error():
                # SQLAlchemy may report a rollback error after releasing the
                # connection. Workflow locks and leases must still be cleaned.
                await original_rollback()
                raise RuntimeError("fixture_rollback_error")

            events = coordinator.stream_turn(
                ChatTurnRequest(
                    db=db,
                    kb_ids=[self.kb.id],
                    workspace_id=self.workspace.id,
                    user=self.user,
                    payload=ChatRequest(question="fixture"),
                )
            )
            with patch.object(db, "rollback", new=rollback_error):
                first = asyncio.create_task(anext(events))
                try:
                    await asyncio.wait_for(reading.wait(), timeout=1)
                    first.cancel()
                    with self.assertRaisesRegex(RuntimeError, "fixture_rollback_error"):
                        await first
                finally:
                    first.cancel()
                    await asyncio.gather(first, return_exceptions=True)
                    await events.aclose()

        async with self.sessions() as db:
            lease = await db.get(ChatTurnLease, conversation_ids[0])
            self.assertLessEqual(lease.expires_at, datetime.now(timezone.utc))
        coordinator.dependencies = dependencies
        async with self.sessions() as db:
            retry = coordinator.stream_turn(
                ChatTurnRequest(
                    db=db,
                    kb_ids=[self.kb.id],
                    workspace_id=self.workspace.id,
                    user=self.user,
                    payload=ChatRequest(question="retry", conversation_id=conversation_ids[0]),
                )
            )
            try:
                self.assertEqual("started", (await anext(retry))["type"])
            finally:
                await retry.aclose()
        await self._probe_connection()

    async def test_closing_budget_degraded_first_frame_cancels_planning_run(self) -> None:
        coordinator = self._agent_coordinator(budget_state="fallback")
        start = AsyncMock()
        with (
            patch("app.api.v1.agent_runs.default_agent_run_coordinator", return_value=coordinator),
            patch.object(coordinator, "_start", new=start),
        ):
            async with self.sessions() as db:
                response = await create_agent_run(
                    self.kb.id,
                    AgentRunRequest(question="fixture"),
                    context=await self._context(db),
                    db=db,
                )
                try:
                    first = _payload(await anext(response.body_iterator))
                    self.assertEqual("budget_degraded", first["type"])
                finally:
                    await response.body_iterator.aclose()
                await asyncio.gather(*tuple(coordinator._cleanup_tasks))
            start.assert_not_awaited()

        async with self.sessions() as db:
            run = await db.scalar(select(AgentRun).where(AgentRun.user_id == self.user.id))
            message = await db.scalar(select(Message).where(Message.agent_run_id == run.id))
            self.assertEqual("cancelled", run.status)
            self.assertEqual("任务已停止。", message.content)
        await self._probe_connection()

    async def test_cancel_scope_after_execution_done_still_finalizes_timeline(self) -> None:
        coordinator = self._agent_coordinator()
        finished = asyncio.Event()
        execution_tasks = []

        async def complete(db, *, run, publish_event, **kwargs):
            execution_tasks.append(asyncio.current_task())
            run.status = "completed"
            await db.commit()
            await publish_event({"type": "done", "run_id": str(run.id), "status": run.status})
            finished.set()
            return run

        with (
            patch("app.api.v1.agent_runs.default_agent_run_coordinator", return_value=coordinator),
            patch.object(coordinator, "_start", new=complete),
        ):
            async with self.sessions() as db:
                response = await create_agent_run(
                    self.kb.id,
                    AgentRunRequest(question="fixture"),
                    context=await self._context(db),
                    db=db,
                )
                first = _payload(await anext(response.body_iterator))
                self.assertEqual("done", first["type"])
                await asyncio.wait_for(finished.wait(), timeout=1)
                self.assertTrue(execution_tasks[0].done())
                with CancelScope() as scope:
                    scope.cancel()
                    await response.body_iterator.aclose()
                await asyncio.gather(*tuple(coordinator._cleanup_tasks))

        async with self.sessions() as db:
            run = await db.get(AgentRun, uuid.UUID(first["run_id"]))
            message = await db.scalar(select(Message).where(Message.agent_run_id == run.id))
            self.assertEqual("completed", run.status)
            self.assertEqual("任务已完成。", message.content)
        await self._probe_connection()
