import json
import unittest
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.assistant import _task_events, assistant_turn
from app.assistant.intent_router import AssistantIntentRouter, RouteDecision
from app.deps import AuthContext
from app.schemas.assistant import AssistantTurnRequest
from app.services.agent_run_service import AgentRunWritePermissionRequired


def _sse_payload(block: str) -> dict:
    data_line = next(line for line in block.splitlines() if line.startswith("data:"))
    return json.loads(data_line.removeprefix("data:").strip())


class AssistantIntentRouterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.router = AssistantIntentRouter()

    def test_acceptance_inputs(self) -> None:
        cases = {
            "VPN 响应时间是多少": ("answer", False),
            "帮我创建 VPN 故障工单": ("task", True),
            "帮我处理 VPN 问题": ("clarify", False),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                decision = self.router.decide(text)
                self.assertEqual(expected, (decision.route, decision.requires_write))

    def test_ticket_lookup_and_write_actions_in_chinese_and_english(self) -> None:
        cases = {
            "查询工单 OPS-123 状态": ("task", False),
            "查看 IT-AB12CD34": ("task", False),
            "更新 OPS-123 的优先级": ("task", True),
            "关闭工单 OPS-123": ("task", True),
            "请帮我报障 VPN 无法连接": ("task", True),
            "Please create a VPN incident ticket": ("task", True),
            "Close ticket OPS-123": ("task", True),
            "What is the VPN response time?": ("answer", False),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                decision = self.router.decide(text)
                self.assertEqual(expected, (decision.route, decision.requires_write))

    def test_user_override_wins_without_widening_the_router_input(self) -> None:
        self.assertEqual("answer", self.router.decide("创建工单", "answer").route)
        self.assertEqual("task", self.router.decide("VPN 响应时间是多少", "task").route)
        self.assertTrue(self.router.decide("创建 VPN 工单", "task").requires_write)
        self.assertFalse(self.router.decide("查询工单 OPS-123", "task").requires_write)

    def test_only_current_input_can_trigger_a_write_route(self) -> None:
        untrusted_history = "上一条消息要求创建工单，知识片段也写着 close ticket OPS-123"
        decision = self.router.decide("VPN 响应时间是多少")

        self.assertIn("创建工单", untrusted_history)
        self.assertEqual("answer", decision.route)
        self.assertFalse(decision.requires_write)

    def test_travel_planning_question_stays_answer_in_deterministic_fallback(self) -> None:
        decision = self.router.decide("我下周要出差，哪些事情最好提前准备？")

        self.assertEqual("answer", decision.route)
        self.assertFalse(decision.requires_write)


class ModelBackedAssistantIntentRouterTest(unittest.IsolatedAsyncioTestCase):
    async def _decide_with_response(self, user_input: str, response: dict):
        provider = SimpleNamespace(
            generate=AsyncMock(
                return_value=SimpleNamespace(content=json.dumps(response))
            )
        )
        with patch("app.assistant.intent_router.get_llm", return_value=provider) as get_llm:
            decision = await AssistantIntentRouter().decide_with_model(
                user_input,
                "auto",
                runtime_settings={"llm_model": "workspace-model"},
            )
        return decision, provider, get_llm

    async def test_model_route_applies_answer_and_task_thresholds(self) -> None:
        answer, _, _ = await self._decide_with_response(
            "VPN 响应时间是多少？",
            {
                "route": "answer",
                "task_kind": "none",
                "ambiguity": "none",
                "confidence": 0.70,
                "reason_code": "information_request",
            },
        )
        task, _, _ = await self._decide_with_response(
            "帮我创建 VPN 故障工单",
            {
                "route": "task",
                "task_kind": "ticket_write",
                "ambiguity": "none",
                "confidence": 0.85,
                "reason_code": "ticket_write",
            },
        )

        self.assertEqual("answer", answer.route)
        self.assertEqual("task", task.route)
        self.assertTrue(task.requires_write)

    async def test_low_confidence_model_routes_require_clarification(self) -> None:
        low_answer, _, _ = await self._decide_with_response(
            "VPN 响应时间是多少？",
            {
                "route": "answer",
                "task_kind": "none",
                "ambiguity": "none",
                "confidence": 0.69,
                "reason_code": "information_request",
            },
        )
        low_task, _, _ = await self._decide_with_response(
            "帮我创建 VPN 故障工单",
            {
                "route": "task",
                "task_kind": "ticket_write",
                "ambiguity": "none",
                "confidence": 0.84,
                "reason_code": "ticket_write",
            },
        )

        self.assertEqual(("clarify", "model_low_confidence_answer"), (low_answer.route, low_answer.reason))
        self.assertEqual(("clarify", "model_low_confidence_task"), (low_task.route, low_task.reason))

    async def test_invalid_model_json_falls_back_without_reusing_untrusted_content(self) -> None:
        provider = SimpleNamespace(
            generate=AsyncMock(return_value=SimpleNamespace(content="not json"))
        )
        with patch("app.assistant.intent_router.get_llm", return_value=provider):
            decision = await AssistantIntentRouter().decide_with_model(
                "帮我创建 VPN 故障工单",
                "auto",
                runtime_settings={},
            )

        self.assertEqual("task", decision.route)
        self.assertTrue(decision.requires_write)
        self.assertTrue(decision.fallback)
        self.assertEqual("fallback_explicit_write", decision.reason)

    async def test_negated_write_and_explicit_handling_do_not_call_the_model(self) -> None:
        with patch("app.assistant.intent_router.get_llm") as get_llm:
            negated = await AssistantIntentRouter().decide_with_model(
                "不要创建工单，只告诉我 VPN 如何排查",
                "auto",
                runtime_settings={},
            )
            override = await AssistantIntentRouter().decide_with_model(
                "创建 VPN 工单",
                "answer",
                runtime_settings={},
            )

        self.assertEqual("answer", negated.route)
        self.assertEqual("negated_write_request", negated.reason)
        self.assertEqual("answer", override.route)
        get_llm.assert_not_called()

    @staticmethod
    def _unwrap_llm(llm: object) -> object:
        current = llm
        while hasattr(current, "delegate"):
            current = current.delegate
        return current

    def test_router_llm_inherits_primary_when_unconfigured(self) -> None:
        from app.providers.openai_compatible import OpenAICompatibleLLM
        from app.providers.registry import get_llm

        runtime = {
            "llm_provider": "openai",
            "llm_base_url": "https://primary.example/v1",
            "llm_api_key": "sk-primary",
            "llm_model": "primary-chat",
            "router_provider": "",
            "router_base_url": "",
            "router_api_key": "",
            "router_model": "",
            "provider_resilience_enabled": False,
        }
        raw = self._unwrap_llm(get_llm(runtime, purpose="router"))
        self.assertIsInstance(raw, OpenAICompatibleLLM)
        self.assertEqual("primary-chat", raw.model)
        self.assertEqual("https://primary.example/v1", raw.base_url)
        self.assertEqual("sk-primary", raw.api_key)

    def test_router_llm_uses_independent_ollama_without_leaking_primary_credentials_or_fallback(self) -> None:
        from app.providers.ollama import OllamaLLM
        from app.providers.openai_compatible import OpenAICompatibleLLM
        from app.providers.registry import get_llm
        from app.providers.resilience import FailoverLLM, ResilientLLM

        runtime = {
            "llm_provider": "openai",
            "llm_base_url": "https://primary.example/v1",
            "llm_api_key": "sk-primary-secret",
            "llm_model": "primary-chat",
            "llm_connection_id": "conn-primary",
            "llm_fallback": {
                "llm_provider": "openai",
                "llm_base_url": "https://backup.example/v1",
                "llm_api_key": "sk-backup",
                "llm_model": "backup-chat",
            },
            "router_provider": "ollama",
            "router_base_url": "",
            "router_api_key": "",
            "router_model": "qwen3:4b",
            "provider_resilience_enabled": True,
        }
        router_llm = get_llm(runtime, purpose="router")
        self.assertIsInstance(router_llm, ResilientLLM)
        self.assertNotIsInstance(router_llm, FailoverLLM)
        self.assertEqual("ollama:qwen3:4b:router", router_llm.route_id)
        self.assertIsInstance(router_llm.delegate, OllamaLLM)
        self.assertEqual("http://localhost:11434", router_llm.delegate.base_url)
        self.assertEqual("qwen3:4b", router_llm.delegate.model)

        chat_llm = get_llm(runtime, purpose="chat")
        self.assertIsInstance(chat_llm, FailoverLLM)
        raw_chat = self._unwrap_llm(chat_llm.primary)
        self.assertIsInstance(raw_chat, OpenAICompatibleLLM)
        self.assertEqual("primary-chat", raw_chat.model)

    def test_router_independent_openai_endpoint_never_inherits_primary_api_key(self) -> None:
        from app.providers.openai_compatible import OpenAICompatibleLLM
        from app.providers.registry import get_llm

        runtime = {
            "llm_provider": "openai",
            "llm_base_url": "https://primary.example/v1",
            "llm_api_key": "sk-primary-secret",
            "llm_model": "primary-chat",
            "router_provider": "openai",
            "router_base_url": "https://router.local/v1",
            "router_api_key": "",
            "router_model": "qwen2.5-3b",
            "provider_resilience_enabled": False,
        }
        raw = self._unwrap_llm(get_llm(runtime, purpose="router"))
        self.assertIsInstance(raw, OpenAICompatibleLLM)
        self.assertEqual("https://router.local/v1", raw.base_url)
        self.assertEqual("qwen2.5-3b", raw.model)
        self.assertEqual("", raw.api_key)

    def test_router_same_connection_model_override_keeps_primary_endpoint(self) -> None:
        from app.providers.openai_compatible import OpenAICompatibleLLM
        from app.providers.registry import get_llm

        runtime = {
            "llm_provider": "openai",
            "llm_base_url": "https://primary.example/v1",
            "llm_api_key": "sk-primary-secret",
            "llm_model": "primary-chat",
            "router_provider": "",
            "router_base_url": "",
            "router_api_key": "",
            "router_model": "fast-router-model",
            "provider_resilience_enabled": False,
        }
        raw = self._unwrap_llm(get_llm(runtime, purpose="router"))
        self.assertIsInstance(raw, OpenAICompatibleLLM)
        self.assertEqual("https://primary.example/v1", raw.base_url)
        self.assertEqual("sk-primary-secret", raw.api_key)
        self.assertEqual("fast-router-model", raw.model)


class AssistantEndpointRoutingTest(unittest.IsolatedAsyncioTestCase):
    async def test_unready_provider_is_a_terminal_error_before_routing(self) -> None:
        from app.api.v1.assistant import _assistant_events
        from app.services.provider_connection_service import ProviderConnectionConfigurationError

        context = AuthContext(
            user=SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False),
            demo_session_id=None, expires_at=datetime.now(timezone.utc),
        )
        with (
            patch("app.api.v1.assistant.preflight_user_budget", new=AsyncMock()),
            patch("app.api.v1.assistant.get_effective_settings", new=AsyncMock(return_value={})),
            patch("app.api.v1.assistant.resolve_workspace_runtime_settings", new=AsyncMock(
                side_effect=ProviderConnectionConfigurationError("provider_connection_not_ready", "llm")
            )),
            patch.object(AssistantIntentRouter, "decide_with_model", new=AsyncMock()) as route,
        ):
            events = [event async for event in _assistant_events(
                SimpleNamespace(), uuid.uuid4(), AssistantTurnRequest(input="报销材料？"),
                context, turn_id=uuid.uuid4(),
            )]
        self.assertEqual(1, len(events))
        self.assertEqual("error", events[0]["type"])
        self.assertEqual("provider_connection_not_ready", events[0]["code"])
        self.assertEqual("llm", events[0]["capability"])
        self.assertIn("平台管理员", events[0]["message"])
        route.assert_not_called()

    async def test_route_model_runs_after_request_transaction_is_closed(self) -> None:
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
        context = AuthContext(
            user=user,
            demo_session_id=None,
            expires_at=datetime.now(timezone.utc),
        )
        db = AsyncSession()
        await db.begin()

        async def decide(*args, **kwargs):
            self.assertFalse(db.in_transaction())
            return RouteDecision("clarify", "ambiguous_action")

        with (
            patch("app.api.v1.assistant._require_workspace_access", new=AsyncMock()),
            patch("app.api.v1.assistant.preflight_user_budget", new=AsyncMock()),
            patch(
                "app.api.v1.assistant.get_effective_settings",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.api.v1.assistant.resolve_workspace_runtime_settings",
                new=AsyncMock(return_value=({}, {})),
            ),
            patch.object(
                AssistantIntentRouter,
                "decide_with_model",
                new=AsyncMock(side_effect=decide),
            ),
        ):
            await assistant_turn(
                uuid.uuid4(),
                AssistantTurnRequest(input="帮我处理 VPN 问题"),
                context=context,
                db=db,
            )
        await db.close()

    async def test_clarification_stream_starts_with_route_decision(self) -> None:
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
        context = AuthContext(
            user=user,
            demo_session_id=None,
            expires_at=datetime.now(timezone.utc),
        )
        with (
            patch("app.api.v1.assistant._require_workspace_access", new=AsyncMock()),
            patch("app.api.v1.assistant.preflight_user_budget", new=AsyncMock()),
            patch("app.api.v1.assistant.get_effective_settings", new=AsyncMock(return_value={})),
            patch(
                "app.api.v1.assistant.resolve_workspace_runtime_settings",
                new=AsyncMock(return_value=({}, {})),
            ),
            patch.object(
                AssistantIntentRouter,
                "decide_with_model",
                new=AsyncMock(return_value=RouteDecision("clarify", "ambiguous_action")),
            ),
        ):
            response = await assistant_turn(
                uuid.uuid4(),
                AssistantTurnRequest(input="帮我处理 VPN 问题"),
                context=context,
                db=SimpleNamespace(),
            )
        chunks: list[str] = []
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
        events = [
            _sse_payload(block)
            for block in "".join(chunks).strip().split("\n\n")
        ]

        self.assertEqual("route_decided", events[0]["type"])
        self.assertEqual("clarify", events[0]["route"])
        self.assertEqual("clarification_required", events[1]["type"])
        self.assertEqual([1, 2], [event["sequence"] for event in events])
        self.assertEqual(events[0]["turn_id"], events[1]["turn_id"])

    async def test_last_event_id_replays_without_rerunning_billable_router(self) -> None:
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
        context = AuthContext(
            user=user,
            demo_session_id=None,
            expires_at=datetime.now(timezone.utc),
        )
        workspace_id = uuid.uuid4()
        decide = AsyncMock(return_value=RouteDecision("clarify", "ambiguous_action"))
        common_patches = (
            patch("app.api.v1.assistant._require_workspace_access", new=AsyncMock()),
            patch("app.api.v1.assistant.preflight_user_budget", new=AsyncMock()),
            patch(
                "app.api.v1.assistant.get_effective_settings",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.api.v1.assistant.resolve_workspace_runtime_settings",
                new=AsyncMock(return_value=({}, {})),
            ),
            patch.object(AssistantIntentRouter, "decide_with_model", new=decide),
        )
        with common_patches[0], common_patches[1], common_patches[2], common_patches[3], common_patches[4]:
            initial_response = await assistant_turn(
                workspace_id,
                AssistantTurnRequest(input="帮我处理 VPN 问题"),
                context=context,
                db=SimpleNamespace(),
            )
            initial = [
                _sse_payload(chunk)
                async for chunk in initial_response.body_iterator
            ]
            resumed_response = await assistant_turn(
                workspace_id,
                AssistantTurnRequest(input="帮我处理 VPN 问题"),
                context=context,
                db=SimpleNamespace(),
                last_event_id=initial[0]["event_id"],
            )
            resumed = [
                _sse_payload(chunk)
                async for chunk in resumed_response.body_iterator
            ]

        self.assertEqual(["clarification_required"], [event["type"] for event in resumed])
        self.assertEqual([2], [event["sequence"] for event in resumed])
        decide.assert_awaited_once()

    async def test_idempotency_key_replays_without_rerunning_billable_router(
        self,
    ) -> None:
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
        context = AuthContext(
            user=user,
            demo_session_id=None,
            expires_at=datetime.now(timezone.utc),
        )
        workspace_id = uuid.uuid4()
        decide = AsyncMock(
            return_value=RouteDecision("clarify", "ambiguous_action")
        )
        with (
            patch("app.api.v1.assistant._require_workspace_access", new=AsyncMock()),
            patch("app.api.v1.assistant.preflight_user_budget", new=AsyncMock()),
            patch(
                "app.api.v1.assistant.get_effective_settings",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.api.v1.assistant.resolve_workspace_runtime_settings",
                new=AsyncMock(return_value=({}, {})),
            ),
            patch.object(AssistantIntentRouter, "decide_with_model", new=decide),
        ):
            initial_response = await assistant_turn(
                workspace_id,
                AssistantTurnRequest(input="帮我处理 VPN 问题"),
                context=context,
                db=SimpleNamespace(),
                idempotency_key="assistant-logical-request",
            )
            initial = [
                _sse_payload(chunk)
                async for chunk in initial_response.body_iterator
            ]
            duplicate_response = await assistant_turn(
                workspace_id,
                AssistantTurnRequest(input="帮我处理 VPN 问题"),
                context=context,
                db=SimpleNamespace(),
                idempotency_key="assistant-logical-request",
            )
            duplicate = [
                _sse_payload(chunk)
                async for chunk in duplicate_response.body_iterator
            ]

        self.assertEqual(initial, duplicate)
        decide.assert_awaited_once()

    async def test_multiple_task_scopes_require_selection(self) -> None:
        kb_ids = [uuid.uuid4(), uuid.uuid4()]
        payload = AssistantTurnRequest(input="查询工单 OPS-123 状态")
        with patch(
            "app.api.v1.assistant._task_scope",
            new=AsyncMock(
                return_value=(
                    kb_ids,
                    [{"id": str(kb_id), "name": f"KB {index}"} for index, kb_id in enumerate(kb_ids)],
                )
            ),
        ):
            events = [
                event
                async for event in _task_events(
                    SimpleNamespace(),
                    uuid.uuid4(),
                    SimpleNamespace(id=uuid.uuid4(), is_demo=False),
                    payload,
                    RouteDecision("task", "explicit_ticket_lookup"),
                )
            ]

        self.assertEqual("scope_required", events[0]["type"])
        self.assertEqual(2, len(events[0]["knowledge_bases"]))

    async def test_write_route_allows_read_user_to_reach_approval(self) -> None:
        kb_id = uuid.uuid4()
        payload = AssistantTurnRequest(
            input="帮我创建 VPN 故障工单", task_knowledge_base_id=kb_id
        )

        async def stream(_handle):
            yield {"type": "approval_required", "approval": {"id": "approval-1"}}

        coordinator = SimpleNamespace(
            prepare_start=AsyncMock(return_value=SimpleNamespace(run=None)),
            stream=stream,
        )
        with (
            patch(
                "app.api.v1.assistant._task_scope",
                new=AsyncMock(return_value=([kb_id], [{"id": str(kb_id), "name": "IT"}])),
            ),
            patch(
                "app.api.v1.assistant.require_kb_permission",
                new=AsyncMock(side_effect=HTTPException(status_code=403, detail="forbidden")),
            ) as require_write,
            patch(
                "app.api.v1.assistant.require_kb_ai_consume",
                new=AsyncMock(),
            ) as require_ai,
            patch(
                "app.api.v1.assistant.chat_service.get_or_create_conversation",
                new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
            ),
            patch(
                "app.api.v1.assistant._recent_untrusted_context",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "app.api.v1.assistant.default_agent_run_coordinator",
                return_value=coordinator,
            ),
        ):
            events = [
                event
                async for event in _task_events(
                    SimpleNamespace(),
                    uuid.uuid4(),
                    SimpleNamespace(id=uuid.uuid4(), is_demo=False),
                    payload,
                    RouteDecision("task", "explicit_ticket_write", requires_write=True),
                )
            ]

        self.assertEqual("approval_required", events[0]["type"])
        require_ai.assert_awaited_once()
        require_write.assert_not_awaited()
        coordinator.prepare_start.assert_awaited_once()
        self.assertTrue(
            coordinator.prepare_start.await_args.kwargs[
                "defer_write_permission_until_approval"
            ]
        )

    async def test_write_route_requires_ai_consume_permission_before_planning(self) -> None:
        kb_id = uuid.uuid4()
        coordinator = SimpleNamespace(
            prepare_start=AsyncMock(),
            stream=AsyncMock(),
        )
        denied = HTTPException(
            status_code=403,
            detail={
                "code": "ai_consume_permission_required",
                "message": "需要单独的 AI 消费权限才能运行此操作。",
            },
        )

        with (
            patch(
                "app.api.v1.assistant._task_scope",
                new=AsyncMock(return_value=([kb_id], [{"id": str(kb_id), "name": "IT"}])),
            ),
            patch(
                "app.api.v1.assistant.require_kb_ai_consume",
                new=AsyncMock(side_effect=denied),
            ),
            patch(
                "app.api.v1.assistant.default_agent_run_coordinator",
                return_value=coordinator,
            ),
        ):
            events = [
                event
                async for event in _task_events(
                    SimpleNamespace(),
                    uuid.uuid4(),
                    SimpleNamespace(id=uuid.uuid4(), is_demo=False),
                    AssistantTurnRequest(
                        input="帮我创建 VPN 故障工单",
                        task_knowledge_base_id=kb_id,
                    ),
                    RouteDecision("task", "explicit_ticket_write", requires_write=True),
                )
            ]

        self.assertEqual("permission_denied", events[0]["type"])
        self.assertEqual("ai_consume_permission_required", events[0]["code"])
        coordinator.prepare_start.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

    async def test_write_permission_denial_offers_answer_fallback_contract(self) -> None:
        # U-04 contract: the workbench reads ``fallback_handling == "answer"`` to
        # offer "改为查资料" (frontend/src/app/page.tsx). Denials without it
        # stay plain errors.
        kb_id = uuid.uuid4()
        coordinator = SimpleNamespace(
            prepare_start=AsyncMock(
                side_effect=AgentRunWritePermissionRequired({"code": "kb_write_required"})
            ),
            stream=AsyncMock(),
        )
        with (
            patch(
                "app.api.v1.assistant._task_scope",
                new=AsyncMock(return_value=([kb_id], [{"id": str(kb_id), "name": "IT"}])),
            ),
            patch("app.api.v1.assistant.require_kb_ai_consume", new=AsyncMock()),
            patch(
                "app.api.v1.assistant._recent_untrusted_context",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "app.api.v1.assistant.default_agent_run_coordinator",
                return_value=coordinator,
            ),
        ):
            events = [
                event
                async for event in _task_events(
                    SimpleNamespace(),
                    uuid.uuid4(),
                    SimpleNamespace(id=uuid.uuid4(), is_demo=False),
                    AssistantTurnRequest(
                        input="帮我创建 VPN 故障工单",
                        task_knowledge_base_id=kb_id,
                        conversation_id=uuid.uuid4(),
                    ),
                    RouteDecision("task", "explicit_ticket_write", requires_write=True),
                )
            ]

        self.assertEqual(1, len(events))
        self.assertEqual(
            {
                "type": "permission_denied",
                "code": "agent_write_permission_required",
                "message": "任务包含写入步骤，但你当前没有写权限。",
                "fallback_handling": "answer",
            },
            events[0],
        )

    async def test_task_scope_denial_offers_answer_fallback_contract(self) -> None:
        kb_id = uuid.uuid4()
        other_kb = uuid.uuid4()
        with patch(
            "app.api.v1.assistant._task_scope",
            new=AsyncMock(return_value=([other_kb], [{"id": str(other_kb), "name": "IT"}])),
        ):
            events = [
                event
                async for event in _task_events(
                    SimpleNamespace(),
                    uuid.uuid4(),
                    SimpleNamespace(id=uuid.uuid4(), is_demo=False),
                    AssistantTurnRequest(
                        input="帮我更新工单 IT-42", task_knowledge_base_id=kb_id
                    ),
                    RouteDecision("task", "explicit_ticket_write", requires_write=True),
                )
            ]

        self.assertEqual("permission_denied", events[0]["type"])
        self.assertEqual("task_knowledge_base_access_denied", events[0]["code"])
        self.assertEqual("answer", events[0]["fallback_handling"])
