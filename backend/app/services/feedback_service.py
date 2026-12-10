"""反馈服务。"""
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation, Message
from app.models.feedback import Feedback
from app.rag.generator import FALLBACK_NO_CONTEXT, FALLBACK_NOT_GROUNDED
from app.schemas.feedback import FeedbackCreate
from app.services.chat_service import CHAT_CANCELLED_MESSAGE, NON_ANSWER_ASSISTANT_MESSAGES
from app.services.feedback_case_service import sync_case_for_feedback

FeedbackKind = Literal["answer_rating", "issue_report"]
RATING_ONLY: frozenset[FeedbackKind] = frozenset({"answer_rating"})
REPORT_ONLY: frozenset[FeedbackKind] = frozenset({"issue_report"})
RATING_AND_REPORT: frozenset[FeedbackKind] = frozenset({"answer_rating", "issue_report"})
NO_FEEDBACK: frozenset[FeedbackKind] = frozenset()

# Verification reasons whose final message is a refusal or failure notice
# rather than a delivered answer. Kept in sync with the workbench UI, which
# decides between rating controls and the issue-report control by the same
# rule (frontend/src/features/workbench/assistant-message.tsx).
UNRESOLVED_VERIFICATION_REASONS = frozenset(
    {
        "budget_exhausted",
        "call_limit_reached",
        "context_budget_exhausted",
        "coverage_incomplete",
        "generation_failed",
        "model_pricing_not_configured",
        "embedding_connection_not_configured",
        "embedding_price_not_approved",
        "embedding_model_unavailable",
        "no_context",
        "answer_not_grounded",
        "verifier_unavailable",
        "workspace_budget_circuit",
    }
)


def allowed_feedback_kinds(message: Message) -> frozenset[FeedbackKind]:
    """Decide which feedback kinds a message can receive.

    Delivered answers take ratings. Refusals and failure notices take issue
    reports so that an unresolved question can still be reported without
    polluting the answer-quality denominator. A ``partial`` answer (R-05:
    verified claims delivered together with the stated gap) takes both.
    Cancelled turns, user turns and task messages take neither.
    """

    if message.role != "assistant" or (message.message_kind or "chat") != "chat":
        return NO_FEEDBACK
    content = (message.content or "").strip()
    if not content:
        return NO_FEEDBACK
    if (
        message.verification_reason == "generation_cancelled"
        or message.content == CHAT_CANCELLED_MESSAGE
    ):
        return NO_FEEDBACK
    if (
        message.content in NON_ANSWER_ASSISTANT_MESSAGES
        or content in {
            FALLBACK_NO_CONTEXT.strip(), FALLBACK_NOT_GROUNDED.strip(),
            "未在知识库中找到与问题相关的内容，无法基于知识库回答。",
        }
        or message.verification_status == "unsupported"
    ):
        return REPORT_ONLY
    # A partial status with real content is a delivered partial answer even
    # though its reason (coverage_incomplete) is also used by refusals.
    if message.verification_status == "partial":
        return RATING_AND_REPORT
    if message.verification_reason in UNRESOLVED_VERIFICATION_REASONS:
        return REPORT_ONLY
    return RATING_ONLY


async def create_or_update_feedback(
    db: AsyncSession,
    user_id,
    payload: FeedbackCreate,
    *,
    message: Message | None = None,
    conversation: Conversation | None = None,
) -> Feedback:
    """Save the feedback row and, given its turn, keep the intake case in
    step with it (O-02). The case is exposed on ``feedback.case``."""

    # One row per (message, user): a later submission replaces the earlier
    # one, including its kind, so a user cannot be counted twice.
    feedback = await db.scalar(
        select(Feedback).where(
            Feedback.message_id == payload.message_id,
            Feedback.user_id == user_id,
        )
    )
    if feedback is None:
        feedback = Feedback(
            message_id=payload.message_id,
            user_id=user_id,
            kind=payload.kind,
            rating=payload.rating,
            reason=payload.reason,
            comment=payload.comment,
        )
        db.add(feedback)
    else:
        feedback.kind = payload.kind
        feedback.rating = payload.rating
        feedback.reason = payload.reason
        feedback.comment = payload.comment
    await db.commit()
    await db.refresh(feedback)
    feedback.case = None
    if message is not None and conversation is not None:
        feedback.case = await sync_case_for_feedback(
            db, feedback, message=message, conversation=conversation, actor_id=user_id
        )
    return feedback
