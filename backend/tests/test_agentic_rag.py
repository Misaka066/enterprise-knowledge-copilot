import unittest
import uuid
import json
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.responses import StreamingResponse

from app.api.v1.chat import chat, chat_turn_coordinator
from app.deps import AuthContext
from app.observability.budget import ModelBudgetExceededError
from app.providers.base import LLMResult
from app.rag.agent.graph import run_agentic_rag
from app.retrieval.vector_search import Candidate
from app.schemas.chat import ChatRequest


def _candidate(content: str, *, chunk_id: uuid.UUID | None = None) -> Candidate:
    return Candidate(
        chunk_id=chunk_id or uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=0,
        content=content,
        heading_path="差旅制度",
        page_from=1,
        page_to=1,
        score=0.8,
    )


class FakeRouterLLM:
    def __init__(
        self,
        content: str = '{"route":"multi_hop","queries":["差旅报销提交时限","报销初审多久"]}',
    ):
        self.content = content
        self.messages: list[dict] = []

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        self.messages = messages
        return LLMResult(content=self.content)


async def _empty_stream():
    if False:
        yield ""


async def _collect_response(response: StreamingResponse) -> list[str]:
    return [chunk async for chunk in response.body_iterator]


def _event_payload(frame: str) -> dict:
    data_line = next(line for line in frame.splitlines() if line.startswith("data:"))
    return json.loads(data_line.removeprefix("data:").strip())


def _context(user: SimpleNamespace) -> AuthContext:
    return AuthContext(user=user, demo_session_id=None, expires_at=datetime.max)


class AgenticRagTest(unittest.IsolatedAsyncioTestCase):
    def _budget_error(self) -> ModelBudgetExceededError:
        return ModelBudgetExceededError(
            budget_date=date(2026, 7, 10),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.01"),
        )

    async def test_router_budget_exhaustion_propagates(self) -> None:
        class Exhausted:
            async def generate(self, *args, **kwargs):
                raise self_error

        self_error = self._budget_error()
        with patch("app.rag.agent.graph.get_llm", return_value=Exhausted()):
            with self.assertRaises(ModelBudgetExceededError):
                await run_agentic_rag(SimpleNamespace(), "问题", [uuid.uuid4()])

    async def test_self_rag_budget_exhaustion_propagates(self) -> None:
        candidates = [_candidate("内容A。"), _candidate("内容B。"), _candidate("内容C。")]
        self_error = self._budget_error()

        class Exhausted:
            async def generate(self, *args, **kwargs):
                raise self_error

        with (
            patch(
                "app.rag.agent.graph.get_llm",
                side_effect=[FakeRouterLLM('{"route":"simple","queries":["问题"]}'), Exhausted()],
            ),
            patch("app.rag.agent.graph.retrieve", new=AsyncMock(return_value=candidates)),
        ):
            with self.assertRaises(ModelBudgetExceededError):
                await run_agentic_rag(
                    SimpleNamespace(),
                    "问题",
                    [uuid.uuid4()],
                    runtime_settings={"enable_agentic": True},
                )

    async def test_multi_hop_route_retrieves_each_subquery_and_dedupes_candidates(self) -> None:
        kb_id = uuid.uuid4()
        first_id = uuid.uuid4()
        first = _candidate("行程结束后7天内提交报销申请。", chunk_id=first_id)
        duplicate = _candidate("行程结束后7天内提交报销申请。", chunk_id=first_id)
        second = _candidate("资料齐全后3个工作日内完成初审。")
        retrieve = AsyncMock(side_effect=[[first], [duplicate, second]])

        with (
            patch("app.rag.agent.graph.get_llm", return_value=FakeRouterLLM()),
            patch("app.rag.agent.graph.retrieve", new=retrieve),
        ):
            result = await run_agentic_rag(
                SimpleNamespace(),
                "差旅报销提交后多久初审?",
                [kb_id],
            )

        self.assertEqual("multi_hop", result.route)
        self.assertEqual(["差旅报销提交时限", "报销初审多久"], result.queries)
        self.assertEqual([first.chunk_id, second.chunk_id], [item.chunk_id for item in result.candidates])
        self.assertIn("差旅报销提交后多久初审?", result.messages[-1]["content"])
        self.assertEqual(2, retrieve.await_count)
        self.assertIsInstance(result.trace_id, str)
        self.assertEqual(
            ["search_kb", "search_kb"],
            [call["tool"] for call in result.tool_calls],
        )
        self.assertEqual(
            ["差旅报销提交时限", "报销初审多久"],
            [call["args"]["query"] for call in result.tool_calls],
        )
        self.assertEqual([1, 2], [call["result_count"] for call in result.tool_calls])

    async def test_crag_corrective_retrieval_when_initial_recall_is_thin(self) -> None:
        # 初检召回过薄(1 条)→ 评估 ambiguous → 纠正式重检索补足到 sufficient。
        kb_id = uuid.uuid4()
        first = _candidate("行程结束后7天内提交报销申请。")
        extra = [_candidate("资料齐全后3个工作日内完成初审。"), _candidate("超标费用需部门审批。")]
        retrieve = AsyncMock(side_effect=[[first], extra])
        runtime_settings = {"enable_agentic": True, "rerank_top_k": 8, "max_generation_context_chunks": 6}
        supported = SimpleNamespace(status="supported")

        with (
            patch("app.rag.agent.graph.get_llm", return_value=FakeRouterLLM('{"route":"simple","queries":["报销时限"]}')),
            patch("app.rag.agent.graph.retrieve", new=retrieve),
            patch("app.rag.agent.graph.verify_answer_with_llm", new=AsyncMock(return_value=supported)),
        ):
            result = await run_agentic_rag(
                SimpleNamespace(), "差旅报销时限", [kb_id], runtime_settings=runtime_settings
            )

        self.assertEqual(2, retrieve.await_count)  # 初检 1 次 + 纠正 1 次
        self.assertEqual(1, result.corrections)
        self.assertEqual("sufficient", result.assessment)
        self.assertEqual(3, len(result.candidates))
        corrective = [c for c in result.tool_calls if c.get("args", {}).get("corrective_round")]
        self.assertEqual(1, len(corrective))
        assessments = [c for c in result.tool_calls if c["tool"] == "assess_retrieval"]
        self.assertEqual("ambiguous", assessments[0]["result"]["quality"])

    async def test_self_rag_corrective_retrieval_when_draft_unsupported(self) -> None:
        # 初检 sufficient(3 条),CRAG 不触发;但草稿自检判 unsupported → 纠正一次。
        kb_id = uuid.uuid4()
        initial = [_candidate("内容A。"), _candidate("内容B。"), _candidate("内容C。")]
        retrieve = AsyncMock(side_effect=[initial, [_candidate("补充内容D。")]])
        runtime_settings = {"enable_agentic": True, "rerank_top_k": 8, "max_generation_context_chunks": 6}
        unsupported = SimpleNamespace(status="unsupported")

        with (
            patch("app.rag.agent.graph.get_llm", return_value=FakeRouterLLM('{"route":"simple","queries":["报销时限"]}')),
            patch("app.rag.agent.graph.retrieve", new=retrieve),
            patch("app.rag.agent.graph.verify_answer_with_llm", new=AsyncMock(return_value=unsupported)),
        ):
            result = await run_agentic_rag(
                SimpleNamespace(), "差旅报销时限", [kb_id], runtime_settings=runtime_settings
            )

        self.assertEqual(2, retrieve.await_count)  # 初检 1 次 + 草稿自检触发纠正 1 次
        self.assertEqual(1, result.corrections)
        self_checks = [c for c in result.tool_calls if c["tool"] == "self_check"]
        self.assertEqual(1, len(self_checks))
        self.assertEqual("unsupported", self_checks[0]["result"]["status"])

    async def test_self_correction_disabled_without_agentic_flag(self) -> None:
        # runtime_settings 缺 enable_agentic → 不做任何评估/纠正,行为同直链路。
        retrieve = AsyncMock(side_effect=[[_candidate("唯一片段。")]])

        with (
            patch("app.rag.agent.graph.get_llm", return_value=FakeRouterLLM('{"route":"simple","queries":["q"]}')),
            patch("app.rag.agent.graph.retrieve", new=retrieve),
        ):
            result = await run_agentic_rag(
                SimpleNamespace(), "问题", [uuid.uuid4()], runtime_settings={"enable_agentic": False}
            )

        self.assertEqual(1, retrieve.await_count)
        self.assertEqual(0, result.corrections)
        self.assertEqual([], [c for c in result.tool_calls if c["tool"] != "search_kb"])

    async def test_router_accepts_fenced_json_plan(self) -> None:
        llm = FakeRouterLLM(
            '```json\n{"route":"multi_hop","queries":["差旅报销提交时限","报销初审多久"]}\n```'
        )
        retrieve = AsyncMock(side_effect=[[_candidate("提交时限为7天。")], [_candidate("初审为3天。")]])

        with (
            patch("app.rag.agent.graph.get_llm", return_value=llm),
            patch("app.rag.agent.graph.retrieve", new=retrieve),
        ):
            result = await run_agentic_rag(
                SimpleNamespace(),
                "差旅报销提交后多久初审?",
                [uuid.uuid4()],
            )

        self.assertEqual("multi_hop", result.route)
        self.assertEqual(["差旅报销提交时限", "报销初审多久"], result.queries)
        self.assertEqual(2, retrieve.await_count)

    async def test_chat_endpoint_preserves_unified_rag_event_payload(self) -> None:
        conversation_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        db = SimpleNamespace(
            get=AsyncMock(return_value=SimpleNamespace(workspace_id=workspace_id))
        )
        observed_requests = []
        trace_id = str(uuid.uuid4())

        async def stream_turn(request):
            observed_requests.append(request)
            yield {"type": "status", "stage": "retrieving"}
            yield {"type": "delta", "delta": "答案 [1]。"}
            yield {
                "type": "done",
                "message_id": str(uuid.uuid4()),
                "conversation_id": str(conversation_id),
                "citations": [],
                "confidence": 0.85,
                "verification_status": "supported",
                "verification_reason": "llm_claims_supported:1/1",
                "trace_id": trace_id,
                "route": "simple",
                "tool_calls": [],
                "execution": {
                    "policy": "balanced-v1",
                    "path": "direct",
                    "model_calls": 3,
                    "call_limit": 7,
                    "calls_by_purpose": {"embedding": 1, "chat": 1, "verifier": 1},
                    "cost": 0.03,
                    "currency": "USD",
                    "cost_basis": "shadow_price",
                    "latency_ms": 20,
                    "corrections": 0,
                    "verification_mode": "llm_batch",
                    "claims_total": 1,
                    "claims_supported": 1,
                    "coverage": "complete",
                    "degraded_reason": None,
                },
            }

        with (
            patch("app.api.v1.chat.require_kb_permission", new=AsyncMock()),
            patch.object(chat_turn_coordinator, "stream_turn", new=stream_turn),
        ):
            response = await chat(
                kb_id,
                ChatRequest(question="差旅报销提交后多久初审?"),
                context=_context(SimpleNamespace(id=uuid.uuid4(), role="admin")),
                db=db,
            )
            events = await _collect_response(response)

        self.assertIsInstance(response, StreamingResponse)
        first = _event_payload(events[0])
        self.assertEqual("phase", first["type"])
        self.assertEqual("retrieving", first["stage"])
        self.assertEqual(1, first["sequence"])
        self.assertEqual("delta", _event_payload(events[1])["type"])
        done = _event_payload(events[-1])
        self.assertEqual(3, done["execution"]["model_calls"])
        self.assertEqual([kb_id], observed_requests[0].kb_ids)
        self.assertEqual(workspace_id, observed_requests[0].workspace_id)


if __name__ == "__main__":
    unittest.main()
