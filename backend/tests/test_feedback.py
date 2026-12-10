import unittest
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.feedback import submit_feedback
from app.deps import AuthContext
from app.models.conversation import Conversation, Message
from app.models.feedback import Feedback
from app.rag.generator import FALLBACK_NO_CONTEXT
from app.schemas.feedback import FeedbackCreate
from app.services.feedback_service import create_or_update_feedback


class FeedbackSession:
    def __init__(self, message: Message, conversation: Conversation) -> None:
        self.message = message
        self.conversation = conversation

    async def get(self, model, object_id):
        if model is Message and object_id == self.message.id:
            return self.message
        if model is Conversation and object_id == self.conversation.id:
            return self.conversation
        return None


def _context(user: SimpleNamespace) -> AuthContext:
    return AuthContext(user=user, demo_session_id=None, expires_at=datetime.max)


class _UpsertSession:
    def __init__(self, existing=None) -> None:
        self.existing = existing
        self.added = []
        self.committed = False

    async def scalar(self, _statement):
        return self.existing

    def add(self, item) -> None:
        self.added.append(item)

    async def commit(self) -> None:
        self.committed = True

    async def refresh(self, _item) -> None:
        return None


class FeedbackUpsertTest(unittest.IsolatedAsyncioTestCase):
    async def test_later_submission_replaces_kind_rating_and_reason(self) -> None:
        user_id = uuid.uuid4()
        message_id = uuid.uuid4()
        existing = Feedback(
            message_id=message_id,
            user_id=user_id,
            kind="answer_rating",
            rating="not_useful",
            reason="",
            comment="答案不准确",
        )
        db = _UpsertSession(existing)

        result = await create_or_update_feedback(
            db,
            user_id,
            FeedbackCreate(
                message_id=message_id,
                kind="issue_report",
                reason="missing_knowledge",
                comment="需要补充制度原文",
            ),
        )

        self.assertIs(existing, result)
        self.assertEqual([], db.added)
        self.assertTrue(db.committed)
        self.assertEqual("issue_report", existing.kind)
        self.assertIsNone(existing.rating)
        self.assertEqual("missing_knowledge", existing.reason)
        self.assertEqual("需要补充制度原文", existing.comment)

    async def test_new_issue_report_is_stored_without_rating(self) -> None:
        db = _UpsertSession(None)
        user_id = uuid.uuid4()

        result = await create_or_update_feedback(
            db,
            user_id,
            FeedbackCreate(message_id=uuid.uuid4(), kind="issue_report", reason="wrong_refusal"),
        )

        self.assertEqual([result], db.added)
        self.assertEqual("issue_report", result.kind)
        self.assertIsNone(result.rating)
        self.assertEqual("wrong_refusal", result.reason)
        self.assertEqual(user_id, result.user_id)


class FeedbackValidationTest(unittest.IsolatedAsyncioTestCase):
    async def test_pure_refusal_notice_never_accepts_answer_rating(self):
        from app.rag.generator import FALLBACK_NOT_GROUNDED, FALLBACK_NO_CONTEXT
        from app.services.feedback_service import allowed_feedback_kinds, REPORT_ONLY
        for content in (FALLBACK_NOT_GROUNDED, FALLBACK_NO_CONTEXT,
                        "未在知识库中找到与问题相关的内容，无法基于知识库回答。"):
            message = Message(role="assistant", message_kind="chat", content=content,
                              verification_status="partial", verification_reason="coverage_incomplete")
            self.assertEqual(REPORT_ONLY, allowed_feedback_kinds(message))

    async def test_task_message_rejects_feedback(self) -> None:
        owner_id = uuid.uuid4()
        conversation = Conversation(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=owner_id,
            title="任务反馈校验",
        )
        message = Message(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            role="assistant",
            message_kind="task",
            content="工单任务正在等待审批。",
        )

        with patch(
            "app.api.v1.feedback.require_conversation_access",
            new=AsyncMock(),
        ):
            with self.assertRaises(HTTPException) as raised:
                await submit_feedback(
                    FeedbackCreate(message_id=message.id, rating="useful"),
                    context=_context(SimpleNamespace(id=owner_id, role="user")),
                    db=FeedbackSession(message, conversation),
                )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual(
            "feedback_requires_answer_message", raised.exception.detail["code"]
        )

    async def test_non_answer_messages_are_not_evaluable(self) -> None:
        cases = [
            ("user", None, "用户问题"),
            ("assistant", "generation_failed", "本轮回答生成失败，请稍后重试。"),
            ("assistant", "embedding_connection_not_configured", "Embedding Provider 未配置或不可用，请联系管理员检查连接设置。"),
            ("assistant", "budget_exhausted", "今日模型调用预算已用尽。"),
            ("assistant", "generation_cancelled", "本轮生成已停止。"),
            ("assistant", "no_context", "知识库暂未覆盖该问题。"),
            ("assistant", "coverage_incomplete", "知识库只覆盖了部分问题。"),
        ]

        for role, reason, content in cases:
            with self.subTest(role=role, reason=reason):
                owner_id = uuid.uuid4()
                conversation = Conversation(
                    id=uuid.uuid4(),
                    knowledge_base_id=uuid.uuid4(),
                    workspace_id=uuid.uuid4(),
                    user_id=owner_id,
                    title="反馈校验",
                )
                message = Message(
                    id=uuid.uuid4(),
                    conversation_id=conversation.id,
                    role=role,
                    content=content,
                    verification_reason=reason,
                )
                create_feedback = AsyncMock()
                with (
                    patch(
                        "app.api.v1.feedback.require_conversation_access",
                        new=AsyncMock(),
                    ),
                    patch(
                        "app.api.v1.feedback.create_or_update_feedback",
                        new=create_feedback,
                    ),
                ):
                    with self.assertRaises(HTTPException) as raised:
                        await submit_feedback(
                            FeedbackCreate(
                                message_id=message.id,
                                rating="not_useful",
                            ),
                            context=_context(SimpleNamespace(id=owner_id, role="user")),
                            db=FeedbackSession(message, conversation),
                        )

                self.assertEqual(422, raised.exception.status_code)
                self.assertEqual(
                    "feedback_requires_answer_message",
                    raised.exception.detail["code"],
                )
                create_feedback.assert_not_awaited()

    async def test_unresolved_messages_accept_issue_reports(self) -> None:
        cases = [
            ("no_context", "unsupported", FALLBACK_NO_CONTEXT, "wrong_refusal"),
            ("coverage_incomplete", "partial", FALLBACK_NO_CONTEXT, "partial_answer"),
            ("missing_or_invalid_citation", "unsupported", FALLBACK_NO_CONTEXT, "wrong_refusal"),
            ("generation_failed", None, "本轮回答生成失败，请稍后重试。", "system_error"),
            ("verifier_unavailable", "unsupported", "答案引用核验暂时不可用。", "system_error"),
            ("budget_exhausted", None, "今日模型调用预算已用尽。", "system_error"),
        ]

        for reason, status, content, report_reason in cases:
            with self.subTest(reason=reason):
                owner_id = uuid.uuid4()
                conversation = Conversation(
                    id=uuid.uuid4(),
                    knowledge_base_id=uuid.uuid4(),
                    workspace_id=uuid.uuid4(),
                    user_id=owner_id,
                    title="未解决问题报告",
                )
                message = Message(
                    id=uuid.uuid4(),
                    conversation_id=conversation.id,
                    role="assistant",
                    content=content,
                    verification_status=status,
                    verification_reason=reason,
                )
                expected = SimpleNamespace(id=uuid.uuid4())
                create_feedback = AsyncMock(return_value=expected)
                payload = FeedbackCreate(
                    message_id=message.id,
                    kind="issue_report",
                    reason=report_reason,
                    comment="我确认知识库里有这份制度",
                )
                with (
                    patch(
                        "app.api.v1.feedback.require_conversation_access",
                        new=AsyncMock(),
                    ),
                    patch(
                        "app.api.v1.feedback.create_or_update_feedback",
                        new=create_feedback,
                    ),
                ):
                    result = await submit_feedback(
                        payload,
                        context=_context(SimpleNamespace(id=owner_id, role="user")),
                        db=FeedbackSession(message, conversation),
                    )

                self.assertIs(expected, result)
                create_feedback.assert_awaited_once()
                self.assertIs(payload, create_feedback.await_args.args[2])

    async def test_delivered_partial_answer_accepts_rating_and_issue_report(self) -> None:
        owner_id = uuid.uuid4()
        conversation = Conversation(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=owner_id,
            title="部分回答",
        )
        message = Message(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            role="assistant",
            content="Scribe 负责持续记录事故时间线 [1]。\n\n以下问题未在知识库中找到充分依据：Incident Commander 的职责",
            verification_status="partial",
            verification_reason="coverage_incomplete",
        )
        for payload in (
            FeedbackCreate(message_id=message.id, rating="useful"),
            FeedbackCreate(message_id=message.id, kind="issue_report", reason="partial_answer"),
        ):
            with self.subTest(kind=payload.kind):
                create_feedback = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
                with (
                    patch("app.api.v1.feedback.require_conversation_access", new=AsyncMock()),
                    patch("app.api.v1.feedback.create_or_update_feedback", new=create_feedback),
                ):
                    await submit_feedback(
                        payload,
                        context=_context(SimpleNamespace(id=owner_id, role="user")),
                        db=FeedbackSession(message, conversation),
                    )
                create_feedback.assert_awaited_once()

    async def test_issue_report_is_rejected_for_answers_and_cancelled_turns(self) -> None:
        cases = [
            ("valid_citation", "supported", "VPN 首次接入需要完成 MFA 绑定。"),
            ("llm_claims_supported:2/2", "supported", "VPN 首次接入需要完成 MFA 绑定。"),
            ("generation_cancelled", None, "本轮生成已停止。"),
        ]
        for reason, status, content in cases:
            with self.subTest(reason=reason):
                owner_id = uuid.uuid4()
                conversation = Conversation(
                    id=uuid.uuid4(),
                    knowledge_base_id=uuid.uuid4(),
                    workspace_id=uuid.uuid4(),
                    user_id=owner_id,
                    title="报告校验",
                )
                message = Message(
                    id=uuid.uuid4(),
                    conversation_id=conversation.id,
                    role="assistant",
                    content=content,
                    verification_status=status,
                    verification_reason=reason,
                )
                create_feedback = AsyncMock()
                with (
                    patch(
                        "app.api.v1.feedback.require_conversation_access",
                        new=AsyncMock(),
                    ),
                    patch(
                        "app.api.v1.feedback.create_or_update_feedback",
                        new=create_feedback,
                    ),
                ):
                    with self.assertRaises(HTTPException) as raised:
                        await submit_feedback(
                            FeedbackCreate(
                                message_id=message.id,
                                kind="issue_report",
                                reason="wrong_refusal",
                            ),
                            context=_context(SimpleNamespace(id=owner_id, role="user")),
                            db=FeedbackSession(message, conversation),
                        )

                self.assertEqual(422, raised.exception.status_code)
                self.assertEqual(
                    "feedback_message_not_reportable",
                    raised.exception.detail["code"],
                )
                create_feedback.assert_not_awaited()

    async def test_issue_report_still_requires_conversation_access(self) -> None:
        owner_id = uuid.uuid4()
        conversation = Conversation(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=owner_id,
            title="他人会话",
        )
        message = Message(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            role="assistant",
            content=FALLBACK_NO_CONTEXT,
            verification_status="unsupported",
            verification_reason="no_context",
        )
        create_feedback = AsyncMock()
        with (
            patch(
                "app.api.v1.feedback.require_conversation_access",
                new=AsyncMock(side_effect=HTTPException(status_code=404)),
            ),
            patch("app.api.v1.feedback.create_or_update_feedback", new=create_feedback),
        ):
            with self.assertRaises(HTTPException) as raised:
                await submit_feedback(
                    FeedbackCreate(
                        message_id=message.id, kind="issue_report", reason="wrong_refusal"
                    ),
                    context=_context(SimpleNamespace(id=uuid.uuid4(), role="user")),
                    db=FeedbackSession(message, conversation),
                )

        self.assertEqual(404, raised.exception.status_code)
        create_feedback.assert_not_awaited()

    def test_feedback_payload_keeps_ratings_and_reports_apart(self) -> None:
        message_id = uuid.uuid4()
        with self.assertRaises(ValidationError):
            FeedbackCreate(message_id=message_id, kind="issue_report")
        with self.assertRaises(ValidationError):
            FeedbackCreate(message_id=message_id, kind="issue_report", reason="wrong_refusal", rating="useful")
        with self.assertRaises(ValidationError):
            FeedbackCreate(message_id=message_id, rating="useful", reason="wrong_refusal")
        with self.assertRaises(ValidationError):
            FeedbackCreate(message_id=message_id, kind="issue_report", reason="made_up")
        with self.assertRaises(ValidationError):
            FeedbackCreate(message_id=message_id)
        legacy = FeedbackCreate(message_id=message_id, rating="not_useful", comment="答案不准确")
        self.assertEqual("answer_rating", legacy.kind)
        self.assertEqual("", legacy.reason)

    async def test_completed_assistant_answer_accepts_feedback(self) -> None:
        owner_id = uuid.uuid4()
        conversation = Conversation(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=owner_id,
            title="反馈校验",
        )
        message = Message(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            role="assistant",
            content="VPN 首次接入需要完成 MFA 绑定。",
            verification_reason="valid_citation",
        )
        expected = SimpleNamespace(id=uuid.uuid4())
        create_feedback = AsyncMock(return_value=expected)
        payload = FeedbackCreate(message_id=message.id, rating="useful")
        with (
            patch(
                "app.api.v1.feedback.require_conversation_access",
                new=AsyncMock(),
            ),
            patch(
                "app.api.v1.feedback.create_or_update_feedback",
                new=create_feedback,
            ),
        ):
            result = await submit_feedback(
                payload,
                context=_context(SimpleNamespace(id=owner_id, role="user")),
                db=FeedbackSession(message, conversation),
            )

        self.assertIs(expected, result)
        create_feedback.assert_awaited_once()

    async def test_demo_feedback_forwards_the_session_boundary_to_conversation_access(self) -> None:
        owner_id = uuid.uuid4()
        sid = str(uuid.uuid4())
        conversation = Conversation(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=owner_id,
            demo_session_id=sid,
            expires_at=datetime.now(timezone.utc),
            title="演示反馈",
        )
        message = Message(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            role="assistant",
            content="VPN 首次接入需要完成 MFA 绑定。",
            verification_reason="valid_citation",
        )
        context = AuthContext(
            user=SimpleNamespace(id=owner_id, role="user", is_demo=True),
            demo_session_id=sid,
            expires_at=datetime.now(timezone.utc),
        )
        access = AsyncMock()

        with (
            patch("app.api.v1.feedback.require_conversation_access", new=access),
            patch(
                "app.api.v1.feedback.create_or_update_feedback",
                new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
            ),
        ):
            await submit_feedback(
                FeedbackCreate(message_id=message.id, rating="useful"),
                context=context,
                db=FeedbackSession(message, conversation),
            )

        access.assert_awaited_once_with(
            ANY,
            conversation,
            context.user,
            demo_session_id=sid,
        )


if __name__ == "__main__":
    unittest.main()
