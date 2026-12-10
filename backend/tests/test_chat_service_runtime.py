import asyncio
import json
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.api.v1.chat import chat, chat_turn_coordinator
from app.deps import AuthContext
from app.models.conversation import Message
from app.observability.budget import (
    EmbeddingConnectionNotConfiguredError,
    ModelBudgetExceededError,
)
from app.rag.execution import RagCompleted, RagDelta, RagProgress
from app.rag.verifier import VerificationResult
from app.retrieval.vector_search import Candidate
from app.schemas.chat import ChatRequest
from app.services.chat_service import (
    CHAT_BUDGET_EXHAUSTED_MESSAGE,
    CHAT_CANCELLED_MESSAGE,
    CHAT_CONFIGURATION_FAILURE_MESSAGES,
    CHAT_FAILURE_MESSAGE,
    _save_assistant_message,
    save_cancelled_assistant_message,
)
from app.services.chat_turn_coordinator import (
    ChatTurnCoordinator,
    ChatTurnDependencies,
    ChatTurnRequest,
    load_history,
)
from app.services.chat_turn_lease import (
    ChatTurnLeaseHandle,
    ChatTurnLeaseLost,
)
from app.services.chat_event_buffer import chat_event_buffer


def _sse_payload(frame: str) -> dict:
    data_line = next(line for line in frame.splitlines() if line.startswith("data:"))
    return json.loads(data_line.removeprefix("data:").strip())


def _candidate() -> Candidate:
    return Candidate(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=0,
        content="报销周期为 7 个工作日。",
        heading_path="制度 > 报销",
        page_from=1,
        page_to=1,
        score=0.9,
    )


def _context(user: SimpleNamespace) -> AuthContext:
    return AuthContext(user=user, demo_session_id=None, expires_at=datetime.max)


class FakeSession:
    def __init__(self, citation_rows=None, kb=None):
        self.added = []
        self.citation_rows = citation_rows or []
        self.statements = []
        self.kb = kb
        self.commit_count = 0
        self.rollback_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, model, object_id):
        return self.kb

    def add(self, item):
        if getattr(item, "id", None) is None:
            item.id = uuid.uuid4()
        self.added.append(item)

    async def flush(self):
        return None

    async def commit(self):
        self.commit_count += 1

    async def rollback(self):
        self.rollback_count += 1

    def in_transaction(self):
        return False

    async def execute(self, statement):
        self.statements.append(statement)

        class Rows:
            def __init__(self, rows):
                self.rows = rows

            def all(self):
                return self.rows

        return Rows(self.citation_rows)


class HistorySession:
    def __init__(self, messages: list[Message]):
        self.messages = messages

    async def scalars(self, statement):
        return self.messages


class CancelSession(FakeSession):
    def __init__(self, *scalar_results):
        super().__init__()
        self.scalar_results = list(scalar_results)

    async def scalar(self, statement):
        self.statements.append(statement)
        return self.scalar_results.pop(0)


def _coordinator(
    stream,
    *,
    conversation_id: uuid.UUID,
    runtime_settings: dict | None = None,
    budget_state: dict | None = None,
    save_assistant=None,
    save_budget=None,
    save_failed=None,
    save_cancelled=None,
    load_memories=None,
    extract_memories=None,
):
    settings = runtime_settings or {
        "enable_agentic": False,
        "enable_graphrag": False,
        "enable_verifier": True,
        "max_generation_context_chunks": 6,
    }
    lease = ChatTurnLeaseHandle(
        conversation_id=conversation_id,
        holder_id=uuid.uuid4(),
        fencing_token=1,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    dependencies = ChatTurnDependencies(
        rag_engine=SimpleNamespace(stream=stream),
        get_or_create_conversation=AsyncMock(return_value=SimpleNamespace(id=conversation_id)),
        load_history=AsyncMock(return_value=[]),
        get_settings=AsyncMock(return_value=settings),
        resolve_workspace_settings=AsyncMock(
            return_value=(settings, budget_state or {"state": "primary"})
        ),
        load_memories=load_memories or AsyncMock(return_value=[]),
        extract_memories=extract_memories or AsyncMock(),
        record_audit=AsyncMock(),
        save_assistant_message=save_assistant or AsyncMock(return_value=(uuid.uuid4(), [])),
        save_budget_exhausted_message=save_budget or AsyncMock(return_value=(uuid.uuid4(), [])),
        save_failed_message=save_failed or AsyncMock(return_value=(uuid.uuid4(), [])),
        save_cancelled_message=save_cancelled or AsyncMock(return_value=uuid.uuid4()),
        preflight_user_budget=AsyncMock(),
        acquire_turn_lease=AsyncMock(return_value=lease),
        renew_turn_lease=AsyncMock(return_value=lease),
        require_turn_lease=AsyncMock(),
        release_turn_lease=AsyncMock(),
    )
    return ChatTurnCoordinator(dependencies), dependencies


def _request(db, *, conversation_id: uuid.UUID | None) -> ChatTurnRequest:
    return ChatTurnRequest(
        db=db,
        kb_ids=[uuid.uuid4(), uuid.uuid4()],
        workspace_id=uuid.uuid4(),
        user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
        payload=ChatRequest(
            question="报销期限是什么?",
            conversation_id=conversation_id,
        ),
    )


class ChatServiceRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_provider_configuration_race_keeps_actionable_durable_failure(self):
        from app.services.provider_connection_service import (
            ProviderConnectionConfigurationError, ProviderCredentialError,
        )
        for error in (
            ProviderConnectionConfigurationError("provider_connection_not_ready", "llm"),
            ProviderCredentialError("provider_credential_invalid", capability="embedding"),
        ):
            with self.subTest(code=error.code):
                conversation_id = uuid.uuid4()
                stream = AsyncMock()
                coordinator, deps = _coordinator(stream, conversation_id=conversation_id)
                deps.resolve_workspace_settings.side_effect = error
                events = [event async for event in coordinator.stream_turn(
                    _request(FakeSession(), conversation_id=conversation_id)
                )]
                self.assertEqual(["started", "delta", "error", "done"], [e["type"] for e in events])
                self.assertEqual(error.code, events[-1]["verification_reason"])
                self.assertEqual(error.capability, events[-2]["capability"])
                saved = deps.save_failed_message.await_args.kwargs
                self.assertEqual(error.code, saved["verification_reason"])
                self.assertIn("平台管理员", saved["content"])
                self.assertEqual(saved["content"], events[-2]["message"])
                stream.assert_not_called()

    async def test_load_history_keeps_only_complete_adjacent_answer_pairs(self) -> None:
        conversation_id = uuid.uuid4()
        rows = [
            Message(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                role="assistant",
                content="没有对应问题的回答",
            ),
            Message(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                role="user",
                content="被连续 user 打断的问题",
            ),
            Message(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                role="user",
                content="报销周期多久?",
            ),
            Message(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                role="assistant",
                content="报销周期为 7 个工作日 [1]。",
            ),
            Message(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                role="assistant",
                content="连续 assistant 也不能进入历史",
            ),
            Message(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                role="user",
                content="这轮会停止吗?",
            ),
            Message(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                role="assistant",
                content=CHAT_CANCELLED_MESSAGE,
            ),
            Message(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                role="user",
                content="历史遗留的半截问题",
            ),
        ]

        history = await load_history(HistorySession(rows), conversation_id)

        self.assertEqual(
            [
                {"role": "user", "content": "报销周期多久?"},
                {"role": "assistant", "content": "报销周期为 7 个工作日 [1]。"},
            ],
            history,
        )

    async def test_route_only_loads_workspace_and_encodes_coordinator_events(self) -> None:
        kb_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        db = FakeSession(kb=SimpleNamespace(workspace_id=workspace_id))
        captured = []

        async def stream_turn(request):
            captured.append(request)
            yield {
                "type": "started",
                "conversation_id": str(uuid.uuid4()),
                "user_message_id": str(uuid.uuid4()),
            }
            yield {
                "type": "done",
                "message_id": str(uuid.uuid4()),
                "conversation_id": str(uuid.uuid4()),
                "citations": [],
                "confidence": 0.0,
                "verification_status": "unsupported",
                "verification_reason": "no_context",
                "trace_id": None,
                "route": None,
                "tool_calls": [],
            }

        with (
            patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()),
            patch.object(chat_turn_coordinator, "stream_turn", new=stream_turn),
        ):
            response = await chat(
                kb_id,
                ChatRequest(question="报销期限是什么?"),
                context=_context(SimpleNamespace(id=uuid.uuid4(), role="admin")),
                db=db,
            )
            frames = [frame async for frame in response.body_iterator]

        payloads = [_sse_payload(frame) for frame in frames]
        self.assertEqual(["started", "done"], [item["type"] for item in payloads])
        self.assertEqual(workspace_id, captured[0].workspace_id)
        self.assertEqual([1, 2], [item["sequence"] for item in payloads])
        self.assertEqual(
            [f"{payloads[0]['turn_id']}:1", f"{payloads[0]['turn_id']}:2"],
            [item["event_id"] for item in payloads],
        )

    async def test_route_prefetch_surfaces_initialization_error_as_http(self) -> None:
        kb_id = uuid.uuid4()
        db = FakeSession(kb=SimpleNamespace(workspace_id=uuid.uuid4()))

        async def failing_stream(request):
            raise HTTPException(status_code=409, detail={"code": "init_failed"})
            yield  # pragma: no cover

        with (
            patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()),
            patch.object(chat_turn_coordinator, "stream_turn", new=failing_stream),
        ):
            with self.assertRaises(HTTPException) as caught:
                await chat(
                    kb_id,
                    ChatRequest(question="报销期限是什么?"),
                    context=_context(SimpleNamespace(id=uuid.uuid4(), role="admin")),
                    db=db,
                )

        self.assertEqual(409, caught.exception.status_code)
        self.assertEqual("init_failed", caught.exception.detail["code"])

    async def test_disconnect_keeps_producer_alive_until_explicit_cancel(self) -> None:
        kb_id = uuid.uuid4()
        db = FakeSession(kb=SimpleNamespace(workspace_id=uuid.uuid4()))
        closed = asyncio.Event()
        user = SimpleNamespace(id=uuid.uuid4(), role="admin")

        async def tracked_stream(request):
            try:
                yield {
                    "type": "started",
                    "conversation_id": str(uuid.uuid4()),
                    "user_message_id": str(uuid.uuid4()),
                }
                await asyncio.Event().wait()
            finally:
                closed.set()

        with (
            patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()),
            patch.object(chat_turn_coordinator, "stream_turn", new=tracked_stream),
        ):
            response = await chat(
                kb_id,
                ChatRequest(question="报销期限是什么?"),
                context=_context(user),
                db=db,
            )
            first = await anext(response.body_iterator)
            await response.body_iterator.aclose()

        payload = _sse_payload(first)
        self.assertEqual("started", payload["type"])
        self.assertFalse(closed.is_set())
        await chat_event_buffer.cancel(
            turn_id=uuid.UUID(payload["turn_id"]),
            user_id=user.id,
            demo_session_id=None,
        )
        await asyncio.wait_for(closed.wait(), timeout=1)

    async def test_existing_conversation_conflict_is_http_409_before_response(
        self,
    ) -> None:
        conversation_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        coordinator, _ = _coordinator(AsyncMock(), conversation_id=conversation_id)
        first_turn = coordinator.stream_turn(
            _request(FakeSession(), conversation_id=conversation_id)
        )
        self.assertEqual("started", (await anext(first_turn))["type"])

        db = FakeSession(kb=SimpleNamespace(workspace_id=workspace_id))
        with (
            patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()),
            patch(
                "app.api.v1.chat.chat_service.require_conversation_access",
                new=AsyncMock(return_value=[kb_id]),
            ),
            patch.object(chat_turn_coordinator, "stream_turn", new=coordinator.stream_turn),
        ):
            with self.assertRaises(HTTPException) as caught:
                await asyncio.wait_for(
                    chat(
                        kb_id,
                        ChatRequest(
                            question="并发问题",
                            conversation_id=conversation_id,
                        ),
                        context=_context(SimpleNamespace(id=uuid.uuid4(), role="admin")),
                        db=db,
                    ),
                    timeout=0.1,
                )

        self.assertEqual(409, caught.exception.status_code)
        self.assertEqual("conversation_turn_in_progress", caught.exception.detail["code"])
        await first_turn.aclose()

    async def test_new_conversation_lock_is_held_before_started(self) -> None:
        conversation_id = uuid.uuid4()
        coordinator, dependencies = _coordinator(AsyncMock(), conversation_id=conversation_id)
        db = FakeSession()
        new_turn = coordinator.stream_turn(_request(db, conversation_id=None))

        started = await anext(new_turn)
        self.assertEqual(str(conversation_id), started["conversation_id"])
        self.assertEqual(1, db.commit_count)
        conflicting_turn = coordinator.stream_turn(
            _request(FakeSession(), conversation_id=conversation_id)
        )
        with self.assertRaises(HTTPException) as caught:
            await anext(conflicting_turn)

        self.assertEqual(409, caught.exception.status_code)
        self.assertEqual(1, dependencies.get_or_create_conversation.await_count)
        await new_turn.aclose()

    async def test_coordinator_passes_loaded_memories_to_rag(self) -> None:
        conversation_id = uuid.uuid4()
        observed_requests = []
        memories = [
            {
                "key": "project_context",
                "value": "VPN 接入治理",
                "scope": "workspace_shared",
                "memory_type": "project_fact",
                "confidence": 0.9,
                "source": "chat",
            }
        ]

        async def capture_stream(request):
            observed_requests.append(request)
            if False:
                yield RagProgress("unused")

        load_memories = AsyncMock(return_value=memories)
        coordinator, _ = _coordinator(
            capture_stream,
            conversation_id=conversation_id,
            load_memories=load_memories,
        )

        events = [
            event
            async for event in coordinator.stream_turn(
                _request(FakeSession(), conversation_id=conversation_id)
            )
        ]

        self.assertEqual(["started", "delta", "done"], [event["type"] for event in events])
        self.assertEqual(memories, observed_requests[0].memories)
        self.assertEqual(observed_requests[0].question, load_memories.await_args.kwargs["question"])
        self.assertEqual(observed_requests[0].history, load_memories.await_args.kwargs["history"])

    async def test_actual_rag_engine_asks_for_ambiguous_memory_entity_in_chat(self) -> None:
        from app.rag.execution import RagExecutionDependencies, RagExecutionEngine

        async def unexpected_retrieval(*args, **kwargs):
            raise AssertionError("clarification must precede knowledge retrieval")

        def unexpected_model(*args, **kwargs):
            raise AssertionError("clarification must not call a model")

        engine = RagExecutionEngine(dependencies=RagExecutionDependencies(
            retrieve_many=unexpected_retrieval, llm_factory=unexpected_model,
        ))
        memories = [{"key": "project_context", "value": name, "scope": "workspace_shared",
                     "memory_type": "project_fact", "confidence": .9, "source": "chat"}
                    for name in ("Atlas", "Boreal")]
        conversation_id = uuid.uuid4()
        coordinator, deps = _coordinator(engine.stream, conversation_id=conversation_id,
                                         load_memories=AsyncMock(return_value=memories))
        request = _request(FakeSession(), conversation_id=conversation_id)
        request.payload.question = "这个项目的状态？"
        events = [event async for event in coordinator.stream_turn(request)]
        clarification = next(event for event in events if event["type"] == "clarification_required")
        self.assertIn("项目名称", clarification["message"])
        self.assertEqual("entity_name", clarification["needs"])
        self.assertEqual([], events[-1]["citations"])
        self.assertEqual("clarify", events[-1]["route"])
        self.assertEqual(0, events[-1]["execution"]["model_calls"])
        self.assertEqual("entity_clarification_required", deps.save_assistant_message.await_args.kwargs["verification_reason"])
        self.assertEqual([], deps.save_assistant_message.await_args.args[3])

    async def test_memory_load_failure_degrades_to_empty_context(self) -> None:
        conversation_id = uuid.uuid4()
        candidate = _candidate()
        observed_memories = []
        verification = VerificationResult(
            answer="报销周期为 7 个工作日 [1]。",
            supported=True,
            status="supported",
            confidence=0.9,
            citations=[candidate],
            reason="supported",
            claims_total=1,
            claims_supported=1,
            coverage="complete",
            verification_mode="deterministic",
        )

        async def completed_stream(request):
            observed_memories.append(request.memories)
            yield RagCompleted(
                answer=verification.answer,
                candidates=[candidate],
                verification=verification,
                messages=[],
                trace_id="trace-memory-load",
                route="simple",
                tool_calls=[],
                execution={"cost": 0.0, "latency_ms": 5},
            )

        db = FakeSession()
        coordinator, dependencies = _coordinator(
            completed_stream,
            conversation_id=conversation_id,
            load_memories=AsyncMock(side_effect=RuntimeError("memory unavailable")),
        )

        events = [
            event
            async for event in coordinator.stream_turn(
                _request(db, conversation_id=conversation_id)
            )
        ]

        self.assertEqual([[]], observed_memories)
        self.assertEqual("done", events[-1]["type"])
        self.assertEqual(1, db.rollback_count)
        dependencies.save_failed_message.assert_not_awaited()

    async def test_completed_turn_trace_is_saved_with_the_answer(self) -> None:
        conversation_id = uuid.uuid4()
        candidate = _candidate()
        verification = VerificationResult(
            answer="报销周期为 7 个工作日 [1]。", supported=True, status="supported",
            confidence=0.9, citations=[candidate], reason="supported", claims_total=1,
            claims_supported=1, coverage="complete", verification_mode="deterministic",
        )
        turn_trace = {"trace_version": 1, "route": "simple"}

        async def completed_stream(request):
            yield RagCompleted(
                answer=verification.answer, candidates=[candidate], verification=verification,
                messages=[], trace_id="trace-g11", route="simple", tool_calls=[],
                execution={"cost": 0.0, "latency_ms": 5}, turn_trace=turn_trace,
            )

        coordinator, dependencies = _coordinator(completed_stream, conversation_id=conversation_id)
        events = [
            event async for event in coordinator.stream_turn(
                _request(FakeSession(), conversation_id=conversation_id)
            )
        ]

        self.assertEqual("done", events[-1]["type"])
        self.assertNotIn("turn_trace", events[-1])
        self.assertEqual(
            turn_trace, dependencies.save_assistant_message.await_args.kwargs["turn_trace"]
        )

    async def test_coordinator_emits_budget_error_and_done(self) -> None:
        conversation_id = uuid.uuid4()
        message_id = uuid.uuid4()
        timeline = []
        budget_error = ModelBudgetExceededError(
            budget_date=date(2026, 7, 10),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.01"),
        )
        budget_error.rag_execution = {
            "cost": 0.01,
            "latency_ms": 25,
            "degraded_reason": "model_budget_exhausted",
        }
        budget_error.rag_token_in = 12
        budget_error.rag_token_out = 3

        async def budget_stream(request):
            yield RagProgress("retrieving")
            raise budget_error

        async def save_budget_message(*args, **kwargs):
            timeline.append("persisted")
            return message_id, []

        save_budget = AsyncMock(side_effect=save_budget_message)
        coordinator, dependencies = _coordinator(
            budget_stream,
            conversation_id=conversation_id,
            save_budget=save_budget,
        )
        events = []
        async for event in coordinator.stream_turn(
            _request(FakeSession(), conversation_id=conversation_id)
        ):
            events.append(event)
            timeline.append(event["type"])

        self.assertEqual(
            ["started", "phase", "error", "done"],
            [item["type"] for item in events],
        )
        self.assertEqual("model_budget_exhausted", events[2]["code"])
        self.assertEqual(CHAT_BUDGET_EXHAUSTED_MESSAGE, events[2]["message"])
        self.assertEqual("budget_exhausted", events[3]["verification_reason"])
        self.assertEqual(0.01, events[3]["execution"]["cost"])
        self.assertLess(timeline.index("persisted"), timeline.index("done"))
        self.assertEqual(12, save_budget.await_args.kwargs["token_in"])
        self.assertEqual(3, save_budget.await_args.kwargs["token_out"])
        dependencies.save_failed_message.assert_not_awaited()

    async def test_coordinator_persists_usage_on_provider_failure(self) -> None:
        conversation_id = uuid.uuid4()
        timeline = []
        provider_error = RuntimeError("provider unavailable")
        provider_error.rag_execution = {
            "cost": 0.02,
            "latency_ms": 41,
            "degraded_reason": "provider_error",
        }
        provider_error.rag_token_in = 21
        provider_error.rag_token_out = 5

        async def failing_stream(request):
            yield RagProgress("retrieving")
            raise provider_error

        async def save_failed_message(*args, **kwargs):
            timeline.append("persisted")
            return uuid.uuid4(), []

        save_failure = AsyncMock(side_effect=save_failed_message)
        coordinator, _ = _coordinator(
            failing_stream,
            conversation_id=conversation_id,
            save_failed=save_failure,
        )
        events = []
        async for event in coordinator.stream_turn(
            _request(FakeSession(), conversation_id=conversation_id)
        ):
            events.append(event)
            timeline.append(event["type"])

        self.assertEqual(
            ["started", "phase", "delta", "done"],
            [item["type"] for item in events],
        )
        self.assertEqual("generation_failed", events[3]["verification_reason"])
        self.assertEqual(0.02, events[3]["execution"]["cost"])
        self.assertLess(timeline.index("persisted"), timeline.index("done"))
        self.assertEqual(21, save_failure.await_args.kwargs["token_in"])
        self.assertEqual(5, save_failure.await_args.kwargs["token_out"])
        self.assertEqual(41, save_failure.await_args.kwargs["latency_ms"])

    async def test_coordinator_attributes_configuration_failures(self) -> None:
        conversation_id = uuid.uuid4()

        async def failing_stream(request):
            yield RagProgress("retrieving")
            raise EmbeddingConnectionNotConfiguredError("missing embedding connection")

        save_failure = AsyncMock(return_value=(uuid.uuid4(), []))
        coordinator, _ = _coordinator(
            failing_stream,
            conversation_id=conversation_id,
            save_failed=save_failure,
        )
        events = [
            event
            async for event in coordinator.stream_turn(
                _request(FakeSession(), conversation_id=conversation_id)
            )
        ]

        message = CHAT_CONFIGURATION_FAILURE_MESSAGES["embedding_connection_not_configured"]
        self.assertEqual(
            ["started", "phase", "delta", "error", "done"],
            [item["type"] for item in events],
        )
        self.assertEqual(message, events[2]["delta"])
        self.assertEqual("embedding_connection_not_configured", events[3]["code"])
        self.assertEqual(message, events[3]["message"])
        self.assertEqual("embedding_connection_not_configured", events[4]["verification_reason"])
        self.assertEqual(message, save_failure.await_args.kwargs["content"])
        self.assertEqual(
            "embedding_connection_not_configured",
            save_failure.await_args.kwargs["verification_reason"],
        )

    async def test_coordinator_replaces_provisional_body_when_persistence_fails(self) -> None:
        conversation_id = uuid.uuid4()
        candidate = _candidate()
        execution = {"cost": 0.03, "latency_ms": 32}
        verification = VerificationResult(
            answer="Scribe 负责记录事故时间线 [1]。",
            supported=True,
            status="supported",
            confidence=0.85,
            citations=[candidate],
            reason="llm_claims_supported:1/1",
            claims_total=1,
            claims_supported=1,
            coverage="complete",
            verification_mode="llm_batch",
        )

        async def completed_stream(request):
            yield RagProgress("generating")
            yield RagDelta("Scribe 负责记录事故时间线 [1]。")
            yield RagCompleted(
                answer=verification.answer,
                candidates=[candidate],
                verification=verification,
                messages=[],
                trace_id="trace-1",
                route="simple",
                tool_calls=[],
                execution=execution,
                token_in=14,
                token_out=6,
            )

        save_failure = AsyncMock(return_value=(uuid.uuid4(), []))
        coordinator, _ = _coordinator(
            completed_stream,
            conversation_id=conversation_id,
            save_assistant=AsyncMock(side_effect=RuntimeError("database unavailable")),
            save_failed=save_failure,
        )
        events = [
            event
            async for event in coordinator.stream_turn(
                _request(FakeSession(), conversation_id=conversation_id)
            )
        ]

        deltas = [item["delta"] for item in events if item["type"] == "delta"]
        self.assertEqual(
            ["Scribe 负责记录事故时间线 [1]。", CHAT_FAILURE_MESSAGE],
            deltas,
        )
        corrections = [item for item in events if item["type"] == "correction_start"]
        self.assertEqual("generation_failed", corrections[-1]["reason"])
        self.assertEqual(0.03, save_failure.await_args.kwargs["cost"])
        self.assertEqual(14, save_failure.await_args.kwargs["token_in"])
        self.assertEqual(6, save_failure.await_args.kwargs["token_out"])

    async def test_success_streams_provisional_delta_before_persistence_and_done(self) -> None:
        conversation_id = uuid.uuid4()
        candidate = _candidate()
        timeline = []
        verification = VerificationResult(
            answer="报销周期为 7 个工作日 [1]。",
            supported=True,
            status="supported",
            confidence=0.9,
            citations=[candidate],
            reason="supported",
            claims_total=1,
            claims_supported=1,
            coverage="complete",
            verification_mode="deterministic",
        )

        async def completed_stream(request):
            yield RagDelta(verification.answer)
            yield RagCompleted(
                answer=verification.answer,
                candidates=[candidate],
                verification=verification,
                messages=[],
                trace_id="trace-success",
                route="simple",
                tool_calls=[],
                execution={"cost": 0.0, "latency_ms": 5},
                token_in=8,
                token_out=4,
            )

        async def save_message(*args, **kwargs):
            timeline.append("persisted")
            return uuid.uuid4(), []

        coordinator, dependencies = _coordinator(
            completed_stream,
            conversation_id=conversation_id,
            save_assistant=AsyncMock(side_effect=save_message),
        )
        async for event in coordinator.stream_turn(
            _request(FakeSession(), conversation_id=conversation_id)
        ):
            timeline.append(event["type"])

        self.assertEqual(["started", "delta", "persisted", "done"], timeline)
        self.assertLess(timeline.index("delta"), timeline.index("persisted"))
        self.assertLess(timeline.index("persisted"), timeline.index("done"))
        dependencies.save_cancelled_message.assert_not_awaited()

    async def test_memory_failure_cannot_change_a_completed_turn(self) -> None:
        conversation_id = uuid.uuid4()
        candidate = _candidate()
        verification = VerificationResult(
            answer="报销周期为 7 个工作日 [1]。",
            supported=True,
            status="supported",
            confidence=0.9,
            citations=[candidate],
            reason="supported",
            claims_total=1,
            claims_supported=1,
            coverage="complete",
            verification_mode="deterministic",
        )

        async def completed_stream(request):
            yield RagProgress("generating")
            yield RagDelta(verification.answer)
            yield RagCompleted(
                answer=verification.answer,
                candidates=[candidate],
                verification=verification,
                messages=[],
                trace_id="trace-memory",
                route="simple",
                tool_calls=[],
                execution={"cost": 0.0, "latency_ms": 5},
                token_in=8,
                token_out=4,
            )

        db = FakeSession()
        extract_memories = AsyncMock(side_effect=RuntimeError("memory unavailable"))
        coordinator, dependencies = _coordinator(
            completed_stream,
            conversation_id=conversation_id,
            extract_memories=extract_memories,
        )
        events = [
            event
            async for event in coordinator.stream_turn(
                _request(db, conversation_id=conversation_id)
            )
        ]

        self.assertEqual(
            ["started", "phase", "delta", "done"],
            [item["type"] for item in events],
        )
        self.assertEqual("trace-memory", events[-1]["trace_id"])
        self.assertEqual(1, db.rollback_count)
        dependencies.save_failed_message.assert_not_awaited()

    async def test_cancellation_stops_execution_without_saving_assistant(self) -> None:
        conversation_id = uuid.uuid4()
        cancelled = asyncio.Event()

        async def execution_stream(request):
            yield RagProgress("retrieving")
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        db = FakeSession()
        coordinator, dependencies = _coordinator(
            execution_stream,
            conversation_id=conversation_id,
        )
        iterator = coordinator.stream_turn(_request(db, conversation_id=conversation_id))
        started = await anext(iterator)
        first = await anext(iterator)
        pending = asyncio.create_task(anext(iterator))
        await asyncio.sleep(0)
        pending.cancel()
        with self.assertRaises(StopAsyncIteration):
            await pending
        await asyncio.wait_for(cancelled.wait(), timeout=1)
        await iterator.aclose()

        self.assertEqual("started", started["type"])
        self.assertEqual("retrieving", first["stage"])
        self.assertEqual(1, db.rollback_count)
        dependencies.save_assistant_message.assert_not_awaited()
        dependencies.save_failed_message.assert_not_awaited()
        dependencies.save_cancelled_message.assert_awaited_once()

    async def test_aclose_after_started_persists_cancelled_terminal(self) -> None:
        conversation_id = uuid.uuid4()
        coordinator, dependencies = _coordinator(AsyncMock(), conversation_id=conversation_id)
        iterator = coordinator.stream_turn(_request(FakeSession(), conversation_id=conversation_id))

        started = await anext(iterator)
        await iterator.aclose()

        self.assertEqual("started", started["type"])
        self.assertNotIn("turn_id", started)
        self.assertNotIn("sequence", started)
        dependencies.save_cancelled_message.assert_awaited_once_with(
            conversation_id,
            uuid.UUID(started["user_message_id"]),
            lease_handle=dependencies.acquire_turn_lease.return_value,
        )

    async def test_cancel_after_provisional_delta_persists_cancelled_terminal(self) -> None:
        conversation_id = uuid.uuid4()
        candidate = _candidate()
        verification = VerificationResult(
            answer="报销周期为 7 个工作日 [1]。",
            supported=True,
            status="supported",
            confidence=0.9,
            citations=[candidate],
            reason="supported",
            claims_total=1,
            claims_supported=1,
            coverage="complete",
            verification_mode="deterministic",
        )

        async def completed_stream(request):
            yield RagProgress("generating")
            yield RagDelta(verification.answer)
            yield RagCompleted(
                answer=verification.answer,
                candidates=[candidate],
                verification=verification,
                messages=[],
                trace_id="trace-late-cancel",
                route="simple",
                tool_calls=[],
                execution={"cost": 0.0, "latency_ms": 5},
                token_in=8,
                token_out=4,
            )

        coordinator, dependencies = _coordinator(completed_stream, conversation_id=conversation_id)
        iterator = coordinator.stream_turn(_request(FakeSession(), conversation_id=conversation_id))

        self.assertEqual("started", (await anext(iterator))["type"])
        self.assertEqual("phase", (await anext(iterator))["type"])
        self.assertEqual("delta", (await anext(iterator))["type"])
        await iterator.aclose()

        dependencies.save_assistant_message.assert_not_awaited()
        dependencies.save_cancelled_message.assert_awaited_once()

    async def test_cancelled_message_uses_fresh_session_and_zero_usage(self) -> None:
        conversation_id = uuid.uuid4()
        user_message_id = uuid.uuid4()
        user_message = Message(
            id=user_message_id,
            conversation_id=conversation_id,
            role="user",
            content="报销期限是什么?",
            created_at=datetime.now(),
        )
        fresh_db = CancelSession(user_message, None)

        with patch(
            "app.services.chat_service.SessionLocal", return_value=fresh_db
        ) as session_factory, patch(
            "app.services.chat_service.require_chat_turn_lease",
            new=AsyncMock(),
        ):
            lease = ChatTurnLeaseHandle(
                conversation_id=conversation_id,
                holder_id=uuid.uuid4(),
                fencing_token=1,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
            message_id = await save_cancelled_assistant_message(
                conversation_id,
                user_message_id,
                lease_handle=lease,
            )

        session_factory.assert_called_once_with()
        self.assertIsInstance(message_id, uuid.UUID)
        assistant = fresh_db.added[0]
        self.assertEqual("assistant", assistant.role)
        self.assertEqual(CHAT_CANCELLED_MESSAGE, assistant.content)
        self.assertEqual(0, assistant.token_in)
        self.assertEqual(0, assistant.token_out)
        self.assertEqual(0.0, assistant.cost)
        self.assertEqual("generation_cancelled", assistant.verification_reason)
        self.assertEqual(1, fresh_db.commit_count)

    async def test_cancelled_message_is_skipped_after_terminal_exists(self) -> None:
        conversation_id = uuid.uuid4()
        user_message_id = uuid.uuid4()
        created_at = datetime.now()
        user_message = Message(
            id=user_message_id,
            conversation_id=conversation_id,
            role="user",
            content="报销期限是什么?",
            created_at=created_at,
        )
        fresh_db = CancelSession(user_message, uuid.uuid4())

        lease = ChatTurnLeaseHandle(
            conversation_id=conversation_id,
            holder_id=uuid.uuid4(),
            fencing_token=1,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        with patch(
            "app.services.chat_service.SessionLocal", return_value=fresh_db
        ), patch(
            "app.services.chat_service.require_chat_turn_lease",
            new=AsyncMock(),
        ):
            message_id = await save_cancelled_assistant_message(
                conversation_id,
                user_message_id,
                lease_handle=lease,
            )

        self.assertIsNone(message_id)
        self.assertEqual([], fresh_db.added)
        self.assertEqual(0, fresh_db.commit_count)

    async def test_cancelled_message_is_skipped_when_turn_lease_is_lost(self) -> None:
        conversation_id = uuid.uuid4()
        user_message_id = uuid.uuid4()
        fresh_db = CancelSession(None, None)
        lease = ChatTurnLeaseHandle(
            conversation_id=conversation_id,
            holder_id=uuid.uuid4(),
            fencing_token=3,
            expires_at=datetime.now(timezone.utc),
        )

        with patch(
            "app.services.chat_service.SessionLocal", return_value=fresh_db
        ), patch(
            "app.services.chat_service.require_chat_turn_lease",
            new=AsyncMock(side_effect=ChatTurnLeaseLost("lost")),
        ):
            message_id = await save_cancelled_assistant_message(
                conversation_id,
                user_message_id,
                lease_handle=lease,
            )

        self.assertIsNone(message_id)
        self.assertEqual([], fresh_db.added)
        self.assertEqual(0, fresh_db.commit_count)

    async def test_cancelled_message_rejects_lease_for_another_conversation(self) -> None:
        lease = ChatTurnLeaseHandle(
            conversation_id=uuid.uuid4(),
            holder_id=uuid.uuid4(),
            fencing_token=1,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        with patch("app.services.chat_service.SessionLocal") as session_factory:
            message_id = await save_cancelled_assistant_message(
                uuid.uuid4(),
                uuid.uuid4(),
                lease_handle=lease,
            )

        self.assertIsNone(message_id)
        session_factory.assert_not_called()

    async def test_save_assistant_message_uses_runtime_model_for_cost(self) -> None:
        candidate = _candidate()
        fake_session = FakeSession(
            [
                (
                    candidate.chunk_id,
                    candidate.document_id,
                    candidate.document_version_id,
                    candidate.seq,
                    "员工报销制度.pdf",
                    3,
                    "page:1",
                    candidate.knowledge_base_id,
                    "员工制度",
                )
            ]
        )

        with (
            patch("app.services.chat_service.SessionLocal", return_value=fake_session),
            patch("app.services.chat_service.estimate_cost", return_value=0.001) as estimate,
        ):
            message_id, citations = await _save_assistant_message(
                uuid.uuid4(),
                "报销周期为 7 个工作日 [1]。",
                [{"role": "user", "content": "报销周期多久?"}],
                [candidate],
                100,
                runtime_settings={"llm_model": "gpt-4o-mini"},
            )

        self.assertIsInstance(message_id, uuid.UUID)
        self.assertTrue(citations)
        self.assertEqual("员工报销制度.pdf", citations[0]["filename"])
        self.assertEqual(3, citations[0]["version_no"])
        self.assertEqual(str(candidate.document_id), citations[0]["document_id"])
        source_sql = str(fake_session.statements[0])
        self.assertIn("chunks.knowledge_base_id", source_sql)
        self.assertIn("conversation_knowledge_bases", source_sql)
        estimate.assert_called_once()
        self.assertEqual("gpt-4o-mini", estimate.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
