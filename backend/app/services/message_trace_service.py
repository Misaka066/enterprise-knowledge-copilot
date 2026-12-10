"""Retention for per-answer traces (G-11, D-11)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.conversation import MessageTrace
from app.models.feedback import FeedbackCase
from app.services.feedback_case_service import TERMINAL_STATUSES


async def delete_expired_message_traces(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Delete traces past ``expires_at``.

    A trace whose message has a feedback case is kept while the case is open
    and for the retention period after it was closed, so a handler can still
    read it when the case is reopened or reviewed.
    """

    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=settings.message_trace_retention_days)
    held = (
        select(FeedbackCase.id)
        .where(
            FeedbackCase.message_id == MessageTrace.message_id,
            or_(
                FeedbackCase.status.notin_(TERMINAL_STATUSES),
                FeedbackCase.resolved_at > cutoff,
                # Dismissed cases carry no resolved_at; ``updated_at`` is a
                # naive UTC timestamp.
                and_(
                    FeedbackCase.resolved_at.is_(None),
                    FeedbackCase.updated_at > cutoff.astimezone(timezone.utc).replace(tzinfo=None),
                ),
            ),
        )
        .exists()
    )
    result = await db.execute(
        delete(MessageTrace).where(MessageTrace.expires_at < now, ~held)
    )
    await db.commit()
    return int(result.rowcount or 0)
