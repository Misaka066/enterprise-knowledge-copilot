"""U-01: follow-ups lean on bounded conversation state, never on history for authority."""

import json
import unittest
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1 import assistant as assistant_api
from app.api.v1.assistant import (
    _clarification_event,
    _conversation_state,
    _task_question,
    assistant_turn,
)
from app.assistant.intent_router import (
    AssistantIntentRouter,
    ConversationState,
    RouteDecision,
    conversation_state_from,
)
from app.deps import AuthContext
from app.models.conversation import Conversation
from app.schemas.assistant import AssistantTurnRequest

KNOWN = ConversationState(("IT-101",))


def _sse_payload(block: str) -> dict:
    data_line = next(line for line in block.splitlines() if line.startswith("data:"))
    return json.loads(data_line.removeprefix("data:").strip())


class ConversationStateTest(unittest.TestCase):
    def test_keys_come_from_user_turns_and_task_messages_most_recent_first(self):
        state = conversation_state_from(
            [
                ("user", "chat", "查一下 IT-100"),
                ("assistant", "task", "工单 OPS-7 已创建"),
                ("user", "chat", "那 IT-101 呢"),
            ]
        )
        self.assertEqual(("IT-101", "OPS-7", "IT-100"), state.ticket_keys)
        self.assertEqual("IT-101", state.ticket_key)

    def test_knowledge_answers_cannot_plant_a_ticket(self):
        state = conversation_state_from(
            [
                ("user", "chat", "VPN 连不上怎么办"),
                ("assistant", "chat", "参考历史工单 OPS-999 的处理办法 [1]"),
            ]
        )
        self.assertEqual((), state.ticket_keys)

    def test_user_typed_lower_case_ticket_is_remembered_when_talking_about_tickets(self):
        state = conversation_state_from([("user", "chat", "查一下工单 it-101")])
        self.assertEqual(("IT-101",), state.ticket_keys)
        self.assertEqual((), conversation_state_from([("assistant", "task", "结果 it-101")]).ticket_keys)

    def test_state_is_bounded_and_lower_case_words_are_not_keys(self):
        state = conversation_state_from(
            [("user", "chat", "AB-1 CD-2 EF-3 GH-4 编码是 utf-8")]
        )
        self.assertEqual(3, len(state.ticket_keys))
        self.assertNotIn("UTF-8", state.ticket_keys)


class FollowUpRoutingTest(unittest.TestCase):
    def setUp(self):
        self.router = AssistantIntentRouter()

    def test_progress_follow_up_resolves_to_known_ticket(self):
        for text in ("那帮我查一下进度", "它的状态怎么样", "处理到哪了？", "进度呢"):
            with self.subTest(text=text):
                decision = self.router.decide(text, state=KNOWN)
                self.assertEqual(("task", "ticket_lookup"), (decision.route, decision.task_kind))
                self.assertFalse(decision.requires_write)
                self.assertEqual("IT-101", decision.resolved_ticket_key)

    def test_vague_request_asks_for_the_action_on_the_known_ticket(self):
        decision = self.router.decide("那帮我处理一下", state=KNOWN)
        self.assertEqual(("clarify", "missing_action"), (decision.route, decision.ambiguity))
        self.assertEqual("IT-101", decision.resolved_ticket_key)
        self.assertFalse(decision.requires_write)

    def test_vague_request_without_state_keeps_the_generic_question(self):
        decision = self.router.decide("帮我处理一下")
        self.assertEqual(("clarify", "action_or_advice"), (decision.route, decision.ambiguity))

    def test_explicit_write_on_a_pronoun_uses_state_for_the_object_only(self):
        decision = self.router.decide("把它关闭", state=KNOWN)
        self.assertEqual(("task", "ticket_write"), (decision.route, decision.task_kind))
        self.assertTrue(decision.requires_write)
        self.assertEqual("IT-101", decision.resolved_ticket_key)

    def test_write_without_any_ticket_asks_for_the_ticket(self):
        for text in ("把它关闭", "关闭工单", "查询工单进度"):
            with self.subTest(text=text):
                decision = self.router.decide(text)
                self.assertEqual(("clarify", "missing_target"), (decision.route, decision.ambiguity))

    def test_questions_and_generic_phrases_are_not_ticket_actions(self):
        # Review P1: "该" in 应该, "这个配置", how-to and yes/no questions.
        for text in (
            "我应该怎么修改密码？",
            "这个配置怎么修改？",
            "应该如何关闭防火墙",
            "该怎么更新驱动",
            "别人把它关闭了吗",
            "工单怎么关闭？",
            "这个方案怎么样？",
            "这个服务的状态码是什么意思",
            "这个问题有进展吗？",
        ):
            for state in (KNOWN, None):
                with self.subTest(text=text, known=state is not None):
                    self.assertIsNone(self.router.follow_up(text, state))

    def test_status_questions_about_the_ticket_are_lookups(self):
        for text in ("它的状态怎么样", "它的进度如何？", "它的状态更新了吗？"):
            with self.subTest(text=text):
                decision = self.router.follow_up(text, KNOWN)
                self.assertEqual(("task", "ticket_lookup"), (decision.route, decision.task_kind))
                self.assertFalse(decision.requires_write)

    def test_reminder_to_update_is_not_a_negation(self):
        from app.assistant.intent_router import _is_negated_write_request

        self.assertFalse(_is_negated_write_request("关闭后别忘了更新工单"))
        self.assertTrue(_is_negated_write_request("先别关闭它"))

    def test_history_never_supplies_the_action(self):
        decision = self.router.decide("VPN 响应时间是多少", state=KNOWN)
        self.assertEqual("answer", decision.route)
        self.assertFalse(decision.requires_write)
        self.assertIsNone(decision.resolved_ticket_key)

    def test_input_naming_its_own_ticket_ignores_state(self):
        decision = self.router.decide("查看 it-202 的进度", state=KNOWN)
        self.assertEqual("task", decision.route)
        self.assertIsNone(decision.resolved_ticket_key)

    def test_creating_a_ticket_needs_no_target(self):
        decision = self.router.decide("帮我创建 VPN 故障工单")
        self.assertEqual(("task", True), (decision.route, decision.requires_write))
        self.assertIsNone(decision.resolved_ticket_key)

    def test_cancel_phrases_end_the_turn(self):
        for text in ("算了", "不用了。", "取消", "never mind"):
            with self.subTest(text=text):
                self.assertEqual("cancelled", self.router.decide(text, state=KNOWN).route)
        self.assertNotEqual("cancelled", self.router.decide("算了一下报销金额对吗").route)

    def test_negated_write_is_not_resolved(self):
        for text in ("不要关闭它，只告诉我怎么排查", "先别把它标记为已解决", "不用更新 OPS-1，看看怎么排查"):
            with self.subTest(text=text):
                decision = self.router.decide(text, state=KNOWN)
                self.assertEqual("answer", decision.route)
                self.assertFalse(decision.requires_write)
        # "别人" is not a negation.
        self.assertEqual("task", self.router.decide("别人已经关闭了 OPS-1 吗，查询状态").route)


class ModelFollowUpTest(unittest.IsolatedAsyncioTestCase):
    async def test_follow_up_rules_run_before_the_model(self):
        with patch("app.assistant.intent_router.get_llm") as get_llm:
            decision = await AssistantIntentRouter().decide_with_model(
                "那帮我查一下进度", "auto", runtime_settings={}, state=KNOWN
            )
        get_llm.assert_not_called()
        self.assertEqual("IT-101", decision.resolved_ticket_key)

    async def test_model_missing_target_becomes_missing_action_when_object_is_known(self):
        provider = SimpleNamespace(
            generate=AsyncMock(
                return_value=SimpleNamespace(
                    content=json.dumps(
                        {
                            "route": "clarify",
                            "task_kind": "none",
                            "ambiguity": "missing_target",
                            "confidence": 0.9,
                            "reason_code": "missing_ticket_target",
                        }
                    )
                )
            )
        )
        with patch("app.assistant.intent_router.get_llm", return_value=provider):
            decision = await AssistantIntentRouter().decide_with_model(
                "这个要怎么弄", "auto", runtime_settings={}, state=KNOWN
            )
        self.assertEqual(("clarify", "missing_action"), (decision.route, decision.ambiguity))
        self.assertEqual("IT-101", decision.resolved_ticket_key)
        # Only the current input reaches the model; the state is not sent.
        sent = provider.generate.await_args.args[0]
        self.assertNotIn("IT-101", json.dumps(sent, ensure_ascii=False))


class ClarificationEventTest(unittest.TestCase):
    def test_each_kind_asks_for_what_is_missing(self):
        target = _clarification_event(RouteDecision("clarify", "x", ambiguity="missing_target"))
        self.assertEqual(("missing_target", "ticket_key"), (target["kind"], target["needs"]))
        action = _clarification_event(
            RouteDecision("clarify", "x", ambiguity="missing_action", resolved_ticket_key="IT-101")
        )
        self.assertEqual("missing_action", action["kind"])
        self.assertIn("IT-101", action["message"])
        # The offered one-click task is read-only; updates must be typed.
        task_options = [item for item in action["options"] if item["handling"] == "task"]
        self.assertEqual(["查看工单 IT-101 的进度"], [item["input"] for item in task_options])
        generic = _clarification_event(RouteDecision("clarify", "x", ambiguity="action_or_advice"))
        self.assertEqual("action_or_advice", generic["kind"])
        unsupported = _clarification_event(RouteDecision("clarify", "x", ambiguity="unsupported"))
        self.assertEqual(["answer"], [item["handling"] for item in unsupported["options"]])

    def test_task_question_names_the_resolved_ticket(self):
        payload = AssistantTurnRequest(input="把它关闭")
        self.assertEqual("把它关闭", _task_question(payload, RouteDecision("task", "x")))
        self.assertEqual(
            "把它关闭（所指工单：IT-101）",
            _task_question(payload, RouteDecision("task", "x", resolved_ticket_key="IT-101")),
        )


class ResolvedTicketKeySchemaTest(unittest.TestCase):
    def test_key_is_normalised_and_validated(self):
        self.assertEqual(
            "IT-101", AssistantTurnRequest(input="关闭它", resolved_ticket_key=" it-101 ").resolved_ticket_key
        )
        with self.assertRaises(ValidationError):
            AssistantTurnRequest(input="关闭它", resolved_ticket_key="IT-101; drop")


class ConversationStateEndpointTest(unittest.IsolatedAsyncioTestCase):
    def _context(self, user_id):
        return AuthContext(
            user=SimpleNamespace(id=user_id, role="user", is_demo=False),
            demo_session_id=None,
            expires_at=datetime.now(timezone.utc),
        )

    async def test_state_needs_conversation_access(self):
        user_id = uuid.uuid4()
        conversation = Conversation(id=uuid.uuid4(), user_id=uuid.uuid4())
        db = SimpleNamespace(get=AsyncMock(return_value=conversation), execute=AsyncMock())
        with patch(
            "app.api.v1.assistant.chat_service.require_conversation_access",
            new=AsyncMock(side_effect=HTTPException(status_code=404)),
        ):
            state = await _conversation_state(
                db,
                AssistantTurnRequest(input="进度呢", conversation_id=conversation.id),
                self._context(user_id),
            )
        self.assertEqual((), state.ticket_keys)
        db.execute.assert_not_awaited()

    async def test_resolved_key_leads_then_conversation_keys(self):
        user_id = uuid.uuid4()
        conversation = Conversation(id=uuid.uuid4(), user_id=user_id)
        run = SimpleNamespace(steps=[
            SimpleNamespace(tool_name="search_knowledge", status="completed", result={"answer": "示例 IT-999"}),
            SimpleNamespace(tool_name="update_ticket", status="completed", result={"ticket": {"key": "OPS-7"}}),
        ])
        rows = [("assistant", "task", "示例 IT-999，OPS-7 已更新", run),
                ("assistant", "task", "无关联任务 IT-998", None), ("user", "chat", "查 IT-100", None)]
        db = SimpleNamespace(
            get=AsyncMock(return_value=conversation),
            execute=AsyncMock(return_value=SimpleNamespace(all=lambda: rows)),
        )
        with patch(
            "app.api.v1.assistant.chat_service.require_conversation_access", new=AsyncMock()
        ):
            state = await _conversation_state(
                db,
                AssistantTurnRequest(
                    input="关闭它", conversation_id=conversation.id, resolved_ticket_key="IT-5"
                ),
                self._context(user_id),
            )
        self.assertEqual(("IT-5", "OPS-7", "IT-100"), state.ticket_keys)


class CancelledStreamTest(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_ends_turn_without_answer_or_task(self):
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
        context = AuthContext(user=user, demo_session_id=None, expires_at=datetime.now(timezone.utc))
        with (
            patch("app.api.v1.assistant._require_workspace_access", new=AsyncMock()),
            patch("app.api.v1.assistant.preflight_user_budget", new=AsyncMock()),
            patch("app.api.v1.assistant.get_effective_settings", new=AsyncMock(return_value={})),
            patch(
                "app.api.v1.assistant.resolve_workspace_runtime_settings",
                new=AsyncMock(return_value=({}, {})),
            ),
            patch("app.assistant.intent_router.get_llm") as get_llm,
            patch.object(assistant_api, "_answer_events") as answer,
            patch.object(assistant_api, "_task_events") as task,
        ):
            response = await assistant_turn(
                uuid.uuid4(), AssistantTurnRequest(input="算了"), context=context, db=SimpleNamespace()
            )
            chunks = [
                chunk.decode() if isinstance(chunk, bytes) else chunk
                async for chunk in response.body_iterator
            ]
        events = [_sse_payload(block) for block in "".join(chunks).strip().split("\n\n")]
        self.assertEqual(["route_decided", "clarification_cancelled"], [e["type"] for e in events])
        self.assertEqual("cancelled", events[0]["route"])
        get_llm.assert_not_called()
        answer.assert_not_called()
        task.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class TaskMessageTest(unittest.TestCase):
    def test_completed_real_task_names_its_ticket(self):
        from app.services.agent_run_service import _task_message_content

        run = SimpleNamespace(execution_mode="normal", status="completed", result={"ticket_key": "IT-7"})
        self.assertEqual("任务已完成，结果为 IT-7。", _task_message_content(run))
        state = conversation_state_from([("assistant", "task", _task_message_content(run))])
        self.assertEqual(("IT-7",), state.ticket_keys)
