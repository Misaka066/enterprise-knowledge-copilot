"""Tests for Phase 1 & Phase 2 observability, failover stripping, snapshot diagnosis, and admin-only latency/trace RBAC."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.v1.agent_runs import _out_for_context as agent_run_out_for_context
from app.api.v1.chat import _sanitize_sse_event, get_conversation, get_message_trace
from app.schemas.agent import AgentRunOut
from app.deps import AuthContext
from app.evaluation.runtime import resolve_variant
from app.models.agent import AgentRun, AgentStep
from app.models.conversation import Conversation, Message, MessageTrace
from app.observability.execution_meter import ExecutionMeter
from app.rag.turn_trace import build_turn_trace
from app.rag.verifier import VerificationResult
from app.services.data_platform_service import SNAPSHOT_REASON_CODES
from app.services.observability_service import (
    _message_status,
    _percentile,
    _run_duration_ms,
    _step_duration_ms,
)


def _auth_ctx(role: str = "user", *, is_demo: bool = False) -> AuthContext:
    user = SimpleNamespace(
        id=uuid.uuid4(),
        role=role,
        email=f"{role}@example.com",
        is_active=True,
        is_demo=is_demo,
    )
    return AuthContext(
        user=user,
        demo_session_id=str(uuid.uuid4()) if is_demo else None,
        expires_at=datetime.now(timezone.utc),
    )


class _DummyConversationDb:
    def __init__(self, conversation: Conversation, messages: list[Message], trace: MessageTrace | None = None):
        self._conversation = conversation
        self._messages = messages
        self._trace = trace

    async def get(self, model, obj_id):
        if model is Conversation and obj_id == self._conversation.id:
            return self._conversation
        if model is Message:
            for m in self._messages:
                if m.id == obj_id:
                    return m
        return None

    async def scalars(self, _stmt):
        return self._messages

    async def scalar(self, _stmt):
        return self._trace

    async def execute(self, _stmt):
        return SimpleNamespace(all=lambda: [])


class EvaluationFallbackStrippingTest(unittest.IsolatedAsyncioTestCase):
    async def test_strip_fallback_allows_dev_experiment_with_production_failover_chain(self) -> None:
        base = {
            "llm_provider": "openai",
            "llm_model": "gpt-4o-mini",
            "llm_fallbacks": [{"provider": "deepseek", "model": "deepseek-chat"}],
            "rerank_provider": "jina",
            "rerank_model": "jina-reranker-v2",
            "rerank_fallbacks": [{"provider": "cohere", "model": "rerank-v3"}],
        }
        with self.assertRaisesRegex(ValueError, "experiment_requires_fixed_route"):
            await resolve_variant(
                None, base, module="generation", parameters={}, strip_fallback=False
            )

        with (
            patch(
                "app.services.provider_connection_service.require_ready_provider_connection",
                new=AsyncMock(),
            ),
            patch(
                "app.services.provider_connection_service.resolve_connection_runtime",
                new=AsyncMock(return_value={"provider": "openai", "model": "gpt-4o-mini"}),
            ),
            patch(
                "app.services.model_price_service.attach_approved_quote",
                new=AsyncMock(side_effect=lambda _db, rt: rt),
            ),
            patch(
                "app.rag.verifier.verifier_runtime",
                return_value={"llm_provider": "openai", "llm_model": "gpt-4o-mini"},
            ),
        ):
            resolved = await resolve_variant(
                None, base, module="generation", parameters={}, strip_fallback=True
            )
        self.assertIsNone(resolved.get("llm_fallbacks"))
        self.assertIsNone(resolved.get("rerank_fallbacks"))
        self.assertEqual("gpt-4o-mini", resolved["llm_model"])


class TurnTraceV2AndFailoverTest(unittest.TestCase):
    def test_execution_meter_records_failover_and_trace_includes_stages_without_raw_text(self) -> None:
        meter = ExecutionMeter()
        meter.record_failover(
            capability="llm",
            from_route="openai/gpt-4o",
            to_route="deepseek/deepseek-chat",
            reason="upstream_timeout",
        )
        self.assertEqual(1, len(meter.failover_events))
        self.assertEqual("deepseek/deepseek-chat", meter.failover_events[0]["to"])

        verification = VerificationResult(
            answer="请重启 VPN 客户端。",
            supported=True,
            status="supported",
            confidence=0.9,
            citations=[],
            reason="supported",
            claims_total=1,
            claims_supported=1,
            coverage="complete",
            verification_mode="llm_batch",
        )
        trace = build_turn_trace(
            route="simple",
            path="rag",
            planned_question="VPN 故障如何处理",
            question_resolution="direct",
            rounds=[],
            packed=[],
            dropped=[],
            answer="SECRET_RAW_ANSWER_TEXT",
            verification=verification,
            execution={
                "latency_ms": 1420,
                "provider_ttft_ms": 340,
                "model_calls": 1,
                "call_limit": 4,
                "calls_by_purpose": {"generation": 1},
                "invocations": [
                    {
                        "purpose": "generation",
                        "capability": "llm",
                        "provider": "deepseek",
                        "model": "deepseek-chat",
                        "latency_ms": 850,
                        "token_in": 320,
                        "token_out": 120,
                        "cost": 0.0012,
                        "status": "completed",
                        "secret_prompt": "SHOULD_BE_DROPPED",
                    }
                ],
                "failover_events": meter.failover_events,
            },
            stages=[
                {"name": "retrieval", "label": "混合检索与重排", "start_ms": 0, "duration_ms": 310, "status": "ok"},
                {"name": "generation", "label": "模型生成回答", "start_ms": 310, "duration_ms": 850, "status": "ok"},
            ],
        )
        self.assertEqual(1, trace["trace_version"])
        self.assertEqual(1420, trace["total_latency_ms"])
        self.assertEqual(340, trace["ttft_ms"])
        self.assertEqual(2, len(trace["stages"]))
        self.assertEqual(1, trace["failover_count"])
        self.assertEqual(1, len(trace["invocations"]))
        self.assertNotIn("secret_prompt", trace["invocations"][0])
        self.assertNotIn("SHOULD_BE_DROPPED", str(trace))
        self.assertNotIn("SECRET_RAW_ANSWER_TEXT", str(trace))


class AdminOnlyLatencyAndTraceRbacTest(unittest.IsolatedAsyncioTestCase):
    async def test_message_trace_forbidden_for_normal_and_demo_users(self) -> None:
        conv = Conversation(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            title="Test",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        msg = Message(
            id=uuid.uuid4(),
            conversation_id=conv.id,
            role="assistant",
            content="答案",
            token_in=10,
            token_out=20,
            cost=0.01,
            latency_ms=1234,
            created_at=datetime.now(timezone.utc),
        )
        trace_row = MessageTrace(
            id=uuid.uuid4(),
            message_id=msg.id,
            trace={"trace_version": 1, "total_latency_ms": 1234},
            created_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc),
        )
        db = _DummyConversationDb(conv, [msg], trace_row)

        for ctx in (_auth_ctx("user"), _auth_ctx("admin", is_demo=True)):
            with self.assertRaises(HTTPException) as exc_info:
                await get_message_trace(msg.id, context=ctx, db=db)
            self.assertEqual(403, exc_info.exception.status_code)

        admin_ctx = _auth_ctx("admin", is_demo=False)
        with patch("app.api.v1.chat.chat_service.require_conversation_access", new=AsyncMock()):
            returned = await get_message_trace(msg.id, context=admin_ctx, db=db)
        self.assertEqual(msg.id, returned.message_id)

    async def test_conversation_hides_latency_and_cost_from_normal_user(self) -> None:
        conv = Conversation(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            title="Test",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        msg = Message(
            id=uuid.uuid4(),
            conversation_id=conv.id,
            role="assistant",
            content="答案",
            token_in=10,
            token_out=20,
            cost=0.025,
            latency_ms=1850,
            created_at=datetime.now(timezone.utc),
        )
        db = _DummyConversationDb(conv, [msg])

        with (
            patch("app.api.v1.chat.chat_service.require_conversation_access", new=AsyncMock()),
            patch("app.api.v1.chat._knowledge_base_summaries", new=AsyncMock(return_value={conv.id: []})),
            patch("app.api.v1.chat.cases_for_messages", new=AsyncMock(return_value={})),
        ):
            user_out = await get_conversation(conv.id, context=_auth_ctx("user"), db=db)
            admin_out = await get_conversation(conv.id, context=_auth_ctx("admin"), db=db)

        self.assertEqual(0, user_out.messages[0].latency_ms)
        self.assertEqual(0.0, user_out.messages[0].cost)
        self.assertEqual(1850, admin_out.messages[0].latency_ms)
        self.assertAlmostEqual(0.025, admin_out.messages[0].cost)

    def test_agent_run_out_strips_timing_for_non_admin(self) -> None:
        now = datetime.now(timezone.utc)
        run = AgentRun(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            input="查询工单 IT-101",
            status="completed",
            trace_id="trace-1",
            execution_mode="normal",
            routing_mode="auto",
            routing_reason="explicit",
            result={"answer": "处理中", "_timing": {"total_duration_ms": 940}},
            created_at=now,
            updated_at=now,
        )
        step = AgentStep(
            id=uuid.uuid4(),
            agent_run_id=run.id,
            sequence=1,
            tool_name="get_ticket",
            status="completed",
            arguments={"ticket_key": "IT-101"},
            result={"status": "open", "_timing": {"duration_ms": 420}},
            created_at=now,
            updated_at=now,
        )
        run.steps = [step]
        run.approvals = []

        admin_view = agent_run_out_for_context(run, _auth_ctx("admin"))
        self.assertEqual(940, admin_view.total_duration_ms)
        self.assertEqual(420, admin_view.steps[0].duration_ms)

        user_view = agent_run_out_for_context(run, _auth_ctx("user"))
        self.assertIsNone(user_view.total_duration_ms)
        self.assertIsNone(user_view.steps[0].duration_ms)
        self.assertNotIn("_timing", user_view.steps[0].result)

        demo_admin_view = agent_run_out_for_context(run, _auth_ctx("admin", is_demo=True))
        self.assertIsNone(demo_admin_view.total_duration_ms)
        self.assertIsNone(demo_admin_view.steps[0].duration_ms)

        # Verify FastAPI response_model=AgentRunOut serialization does not reconstruct stripped timings
        app = FastAPI()

        @app.get("/test-run", response_model=AgentRunOut)
        def _test_route():
            return agent_run_out_for_context(run, _auth_ctx("user"))

        with TestClient(app) as client:
            resp = client.get("/test-run")
        self.assertEqual(200, resp.status_code)
        body = resp.json()
        self.assertIsNone(body["total_duration_ms"])
        self.assertNotIn("_timing", body["result"])
        self.assertIsNone(body["steps"][0]["duration_ms"])
        self.assertNotIn("_timing", body["steps"][0]["result"])

    def test_sse_event_sanitizer_strips_admin_diagnostics_for_non_admin(self) -> None:
        done_event = {
            "type": "done",
            "message_id": "m-1",
            "latency_ms": 1400,
            "cost": 0.01,
            "execution": {
                "latency_ms": 1400,
                "provider_ttft_ms": 310,
                "cost": 0.01,
                "model_calls": 2,
                "failover_events": [{"from": "a", "to": "b"}],
                "invocations": [{"model": "gpt-4o"}],
                "answer_origin": "rag",
            },
        }
        user_event = _sanitize_sse_event(done_event, include_admin_metrics=False)
        self.assertNotIn("latency_ms", user_event)
        self.assertNotIn("cost", user_event)
        self.assertEqual({"answer_origin": "rag"}, user_event["execution"])

        admin_event = _sanitize_sse_event(done_event, include_admin_metrics=True)
        self.assertEqual(1400, admin_event["execution"]["latency_ms"])
        self.assertEqual(1, len(admin_event["execution"]["failover_events"]))


class ObservabilityHelpersTest(unittest.TestCase):
    def test_percentile_and_status_helpers(self) -> None:
        self.assertIsNone(_percentile([], 0.95))
        self.assertEqual(50, _percentile([10, 50, 90], 0.5))
        self.assertEqual(90, _percentile([10, 50, 90], 0.95))

        self.assertEqual("failed", _message_status(SimpleNamespace(verification_status="failed", verification_reason=None)))
        self.assertEqual("degraded", _message_status(SimpleNamespace(verification_status="partial", verification_reason=None)))
        self.assertEqual("completed", _message_status(SimpleNamespace(verification_status="supported", verification_reason="supported")))

        step = SimpleNamespace(result={"_timing": {"duration_ms": 315}})
        self.assertEqual(315, _step_duration_ms(step))
        run = SimpleNamespace(result={"_timing": {"total_duration_ms": 1200}}, created_at=None, updated_at=None)
        self.assertEqual(1200, _run_duration_ms(run, [step]))

    def test_snapshot_reason_codes_complete(self) -> None:
        self.assertIn("snapshot_source_deleted", SNAPSHOT_REASON_CODES)
        self.assertIn("snapshot_chunks_missing", SNAPSHOT_REASON_CODES)
        self.assertIn("snapshot_content_drifted", SNAPSHOT_REASON_CODES)


if __name__ == "__main__":
    unittest.main()
