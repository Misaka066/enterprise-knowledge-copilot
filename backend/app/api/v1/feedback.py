from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import api_error
from app.db import get_db
from app.deps import AuthContext, ensure_demo_capability, get_auth_context
from app.models.conversation import Conversation, Message
from app.schemas.feedback import FeedbackCreate, FeedbackOut
from app.services.feedback_service import (
    allowed_feedback_kinds,
    create_or_update_feedback,
)
from app.services.chat_service import require_conversation_access

router = APIRouter()


@router.post("/feedback", response_model=FeedbackOut, status_code=status.HTTP_201_CREATED)
async def submit_feedback(
    payload: FeedbackCreate,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    ensure_demo_capability(context, "feedback")
    user = context.user
    message = await db.get(Message, payload.message_id)
    if message is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")

    conversation = await db.get(Conversation, message.conversation_id)
    if conversation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
        )
    await require_conversation_access(
        db, conversation, user, demo_session_id=context.demo_session_id
    )
    allowed = allowed_feedback_kinds(message)
    kind = getattr(payload, "kind", "answer_rating")
    if kind == "answer_rating" and "answer_rating" not in allowed:
        raise api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "feedback_requires_answer_message",
            "只能评价已完成的助手回答。",
        )
    if kind == "issue_report" and "issue_report" not in allowed:
        raise api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "feedback_message_not_reportable",
            "只能对未解决的回答（拒答、覆盖不全或处理失败）报告问题。",
        )
    return await create_or_update_feedback(
        db, user.id, payload, message=message, conversation=conversation
    )
