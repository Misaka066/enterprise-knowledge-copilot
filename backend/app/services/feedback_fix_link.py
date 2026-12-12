"""Keep feedback cases honest when the document that fixed them changes (W-04).

A case links its fix as "this document at this version or later". Publishing
a newer version, changing when the document applies, or deleting it changes
what the fix actually serves, so a regression result recorded before that no
longer describes the served content. Open cases lose their result and must be
re-run; resolved cases are marked "fix changed" but never reopened
automatically. Kept free of RAG and chat imports so the document service and
the ingestion worker can call it inside their own transactions.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.feedback import FeedbackCase
from app.services.audit_service import record_audit_log

FIX_CHANGE_REASONS = ("superseded", "applicability_changed", "deleted")
_CLOSED_WITHOUT_FIX = frozenset({"dismissed"})


async def on_fix_content_changed(
    db: AsyncSession,
    document_ids: uuid.UUID | list[uuid.UUID],
    *,
    reason: str,
    actor_id: uuid.UUID | None,
) -> list[uuid.UUID]:
    """Invalidate regression results that relied on these documents.

    Runs in the caller's transaction and never commits. Returns the affected
    case ids. ``actor_id`` is ``None`` for worker promotions; the case fields
    still record the change, only the audit entry is skipped.
    """

    if reason not in FIX_CHANGE_REASONS:
        raise ValueError(f"unknown fix change reason: {reason}")
    ids = [document_ids] if isinstance(document_ids, uuid.UUID) else list(dict.fromkeys(document_ids))
    if not ids:
        return []
    cases = list(
        await db.scalars(
            select(FeedbackCase)
            .where(FeedbackCase.linked_document_id.in_(ids))
            .order_by(FeedbackCase.id)
            .with_for_update().execution_options(populate_existing=True)
        )
    )
    now = datetime.now(timezone.utc)
    affected: list[uuid.UUID] = []
    for case in cases:
        if not isinstance(case, FeedbackCase) or case.status in _CLOSED_WITHOUT_FIX:
            continue
        previous_regression = case.regression_status
        if case.status != "resolved":
            case.regression_token = None
            case.regression_status = "not_run"
            case.regression_detail = None
            case.regression_at = None
        case.fix_changed_at = now
        case.fix_changed_reason = reason
        affected.append(case.id)
        if actor_id is not None:
            await record_audit_log(
                db,
                actor_id=actor_id,
                action="feedback_case.fix_content_changed",
                resource_type="feedback_case",
                resource_id=case.id,
                metadata={
                    "reason": reason,
                    "document_id": str(case.linked_document_id),
                    "status": case.status,
                    "previous_regression_status": previous_regression,
                },
                commit=False,
            )
    return affected
