"""Intake queue for reported turns (O-02).

A report is not an answer correction: nothing here rewrites knowledge or an
answer. The case gives the report an owner, a status, the knowledge version
that fixed it, a regression result on the *current* served content and the
reply the reporter sees. Two rules are enforced here rather than in the UI:
a case cannot be ``resolved`` without a passed answer-level regression, and a
failed regression parks a ``fixed`` case in ``regression_failed`` instead of
letting it be closed.
"""

from __future__ import annotations

import contextlib
import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.redaction import RedactionAllowlist, redact_text_value
from app.services.redaction_policy import redaction_allowlist_for
from app.models.conversation import Citation, Conversation, Message
from app.models.document import Document, DocumentVersion
from app.models.eval import EvalQuestion
from app.models.feedback import Feedback, FeedbackCase
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.models.workspace import WorkspaceMember
from app.rag.execution import RagCompleted, RagExecutionEngine, RagExecutionRequest
from app.retrieval.pipeline import retrieve_many
from app.retrieval.applicability import business_today, superseded_condition
from app.services.audit_service import record_audit_log
from app.services.chat_service import load_conversation_scope
from app.services.workspace_service import MANAGE_ROLES

CASE_STATUSES = (
    "open",
    "triaged",
    "in_progress",
    "fixed",
    "regression_failed",
    "resolved",
    "dismissed",
)
TERMINAL_STATUSES = frozenset({"resolved", "dismissed"})
# Statuses a handler may move a case to from each status. ``regression_failed``
# is only ever entered by a failed regression, ``resolved`` only after a passed one.
TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset({"triaged", "in_progress", "dismissed"}),
    "triaged": frozenset({"in_progress", "dismissed"}),
    # A case that turns out unfixable (knowledge base gone, question not
    # re-askable) must still have a reasoned, audited exit.
    "in_progress": frozenset({"fixed", "dismissed"}),
    "fixed": frozenset({"resolved", "in_progress", "dismissed"}),
    "regression_failed": frozenset({"in_progress", "dismissed"}),
    "resolved": frozenset(),
    "dismissed": frozenset(),
}
# Triage fields are frozen once a case is closed; notes and replies stay editable.
_FROZEN_WHEN_CLOSED = frozenset(
    {"category", "assignee_id", "linked_document_version_id", "regression_question"}
)
REGRESSION_QUESTION_SOURCES = ("original", "standalone", "manual", "needs_completion")
_REGRESSION_QUESTION_MAX_CHARS = 2000
# Verification reasons that describe the pipeline failing, not the content:
# a regression that hit one of these proves nothing either way.
_INFRASTRUCTURE_REASONS = frozenset(
    {
        "budget_exhausted",
        "call_limit_reached",
        "context_budget_exhausted",
        "generation_failed",
        "model_pricing_not_configured",
        "embedding_connection_not_configured",
        "embedding_price_not_approved",
        "embedding_model_unavailable",
        "verifier_unavailable",
        "workspace_budget_circuit",
    }
)
REPORTER_WITHDREW = "reporter_withdrew"
CASE_CATEGORIES = (
    "",
    "missing_knowledge",
    "wrong_answer",
    "retrieval_miss",
    "wrong_refusal",
    "system_failure",
    "other",
)
# The reporter's structured reason pre-fills the category where it maps
# one-to-one; a partial answer or a bare "not useful" needs a human.
_INITIAL_CATEGORY = {
    "wrong_refusal": "wrong_refusal",
    "missing_knowledge": "missing_knowledge",
    "system_error": "system_failure",
}
REGRESSION_STATUSES = ("not_run", "pending", "passed", "failed")
REGRESSION_ALLOWED_STATUSES = frozenset({"open", "triaged", "in_progress", "fixed", "regression_failed"})
_REGRESSION_CANDIDATE_LIMIT = 10
EVAL_SUITE_NAME = "feedback-cases"


class InvalidFeedbackCaseTransition(ValueError):
    """str(exc) is a stable error code."""

    def __init__(self, code: str, *, stale_reason: str | None = None):
        super().__init__(code)
        self.stale_reason = stale_reason


def case_warranted(feedback: Feedback) -> bool:
    """Every issue report opens a case; a "not useful" rating only when the
    user said why. A silent thumbs-down stays a metric."""

    if feedback.kind == "issue_report":
        return True
    return (
        feedback.kind == "answer_rating"
        and feedback.rating == "not_useful"
        and bool((feedback.comment or "").strip())
    )


def _redact(value: str | None, allowlist: RedactionAllowlist | None = None) -> str:
    """Comments, notes and replies stay fully redacted; question and answer
    snapshots keep what the knowledge base's allowlist keeps (Q-01), so a
    regression asks the same question the chunks can answer."""

    text = (value or "").strip()
    return redact_text_value(text, allowlist)[0] if text else ""


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _question_for(db: AsyncSession, message: Message) -> str:
    """The user turn the reported answer replied to: the latest user message
    of the same conversation that is not later than the answer."""

    question = await db.scalar(
        select(Message.content)
        .where(
            Message.conversation_id == message.conversation_id,
            Message.role == "user",
            Message.message_kind == "chat",
            Message.created_at <= message.created_at,
            Message.id != message.id,
        )
        .order_by(Message.created_at.desc())
        .limit(1)
    )
    return str(question or "")


async def _prior_user_turns(db: AsyncSession, message: Message) -> int:
    count = await db.scalar(
        select(func.count())
        .select_from(Message)
        .where(
            Message.conversation_id == message.conversation_id,
            Message.role == "user",
            Message.message_kind == "chat",
            Message.created_at <= message.created_at,
            Message.id != message.id,
        )
    )
    return int(count or 0)


async def _regression_question_for(
    db: AsyncSession,
    message: Message,
    question_text: str,
    allowlist: RedactionAllowlist | None = None,
) -> tuple[str, str]:
    """What a regression re-asks for this answer, and where it came from (W-03).

    A follow-up is only replayable through the standalone question the
    planner produced. When the pipeline could not resolve the reference, or
    the answer predates that record and is not the first turn, a handler has
    to write the question before any regression runs.
    """

    resolution = getattr(message, "question_resolution", None)
    standalone = (getattr(message, "standalone_question", None) or "").strip()
    if resolution == "planned" and standalone:
        return _redact(standalone, allowlist), "standalone"
    if resolution == "original":
        return question_text, "original"
    if resolution == "unresolved":
        return "", "needs_completion"
    if await _prior_user_turns(db, message) > 1:
        return "", "needs_completion"
    return question_text, "original"


async def _citation_locators(db: AsyncSession, message_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = list(
        await db.scalars(
            select(Citation).where(Citation.message_id == message_id).order_by(Citation.citation_index, Citation.id)
        )
    )
    return [
        {
            "citation_index": getattr(row, "citation_index", None),
            "document_id": str(row.source_document_id) if row.source_document_id else None,
            "document_version_id": (
                str(row.source_document_version_id) if row.source_document_version_id else None
            ),
            "knowledge_base_id": (
                str(row.source_knowledge_base_id) if row.source_knowledge_base_id else None
            ),
            "chunk_id": str(row.chunk_id) if row.chunk_id else None,
            "filename": row.source_filename or "",
            "version_no": int(row.source_version_no or 0),
            "page": int(row.page or 0),
            "heading_path": row.heading_path or "",
            "source_ref": row.source_ref or "",
            "chunk_seq": int(row.source_chunk_seq or 0),
        }
        for row in rows
    ]


def _source_kind(feedback: Feedback) -> str:
    return "issue_report" if feedback.kind == "issue_report" else "not_useful_rating"


def _reporter_reason(feedback: Feedback) -> str:
    return feedback.reason if feedback.kind == "issue_report" else str(feedback.rating or "")


async def sync_case_for_feedback(
    db: AsyncSession,
    feedback: Feedback,
    *,
    message: Message,
    conversation: Conversation,
    actor_id: uuid.UUID,
) -> FeedbackCase | None:
    """Open, refresh, reopen or withdraw the case behind a feedback row.

    Called after the feedback row is saved; commits together with the audit
    entry. Demo conversations never open cases.
    """

    existing = await db.scalar(select(FeedbackCase).where(FeedbackCase.feedback_id == feedback.id))
    warranted = case_warranted(feedback) and conversation.demo_session_id is None
    if not warranted:
        if existing is None:
            return None
        if existing.status == "open":
            # The reporter replaced the report with a rating before anyone
            # picked it up: nothing left to handle.
            existing.regression_token = None
            existing.status = "dismissed"
            existing.handler_note = (
                f"{existing.handler_note}\n{REPORTER_WITHDREW}".strip()
                if existing.handler_note
                else REPORTER_WITHDREW
            )
            await record_audit_log(
                db,
                actor_id=actor_id,
                action="feedback_case.transition",
                resource_type="feedback_case",
                resource_id=existing.id,
                metadata={"from": "open", "to": "dismissed", "reason": REPORTER_WITHDREW},
                commit=False,
            )
            await db.commit()
            await db.refresh(existing)
        # Work already started (or finished): the handler decides; the
        # reporter keeps seeing the case they opened.
        return existing

    reason = _reporter_reason(feedback)
    if existing is None:
        scope = await load_conversation_scope(db, conversation)
        allowlist = await redaction_allowlist_for(db, conversation.knowledge_base_id)
        question_text = _redact(await _question_for(db, message), allowlist)
        regression_question, regression_source = await _regression_question_for(
            db, message, question_text, allowlist
        )
        case = FeedbackCase(
            feedback_id=feedback.id,
            workspace_id=conversation.workspace_id,
            knowledge_base_id=conversation.knowledge_base_id,
            scope_knowledge_base_ids=[str(kb_id) for kb_id in scope],
            conversation_id=conversation.id,
            message_id=message.id,
            reporter_id=feedback.user_id,
            source_kind=_source_kind(feedback),
            reporter_reason=reason,
            reporter_comment=_redact(feedback.comment),
            question_text=question_text,
            regression_question=regression_question,
            regression_question_source=regression_source,
            answer_text=_redact(message.content, allowlist),
            verification_status=message.verification_status,
            verification_reason=message.verification_reason,
            citations=await _citation_locators(db, message.id),
            status="open",
            category=_INITIAL_CATEGORY.get(reason, ""),
        )
        db.add(case)
        await db.flush()
        await record_audit_log(
            db,
            actor_id=actor_id,
            action="feedback_case.opened",
            resource_type="feedback_case",
            resource_id=case.id,
            metadata={
                "workspace_id": str(conversation.workspace_id),
                "message_id": str(message.id),
                "source_kind": case.source_kind,
                "reporter_reason": reason,
            },
            commit=False,
        )
        await db.commit()
        await db.refresh(case)
        return case

    existing.source_kind = _source_kind(feedback)
    existing.reporter_reason = reason
    existing.reporter_comment = _redact(feedback.comment)
    reopenable = existing.status == "resolved" or (
        existing.status == "dismissed" and REPORTER_WITHDREW in (existing.handler_note or "")
    )
    if reopenable:
        # Reported again after a resolution (or after the reporter's own
        # withdrawal): the earlier outcome and its reply no longer hold. A
        # handler's dismissal stands; the new comment is kept on the record.
        previous = existing.status
        existing.regression_token = None
        existing.status = "open"
        existing.regression_status = "not_run"
        existing.regression_detail = None
        existing.regression_at = None
        existing.resolved_at = None
        existing.user_visible_reply = ""
        existing.replied_at = None
        if not existing.category:
            existing.category = _INITIAL_CATEGORY.get(reason, "")
        await record_audit_log(
            db,
            actor_id=actor_id,
            action="feedback_case.transition",
            resource_type="feedback_case",
            resource_id=existing.id,
            metadata={"from": previous, "to": "open", "reason": "reported_again"},
            commit=False,
        )
    await db.commit()
    await db.refresh(existing)
    return existing


async def case_for_feedback(db: AsyncSession, feedback_id: uuid.UUID) -> FeedbackCase | None:
    return await db.scalar(select(FeedbackCase).where(FeedbackCase.feedback_id == feedback_id))


async def cases_for_messages(
    db: AsyncSession, message_ids: list[uuid.UUID]
) -> dict[uuid.UUID, FeedbackCase]:
    if not message_ids:
        return {}
    rows = await db.scalars(select(FeedbackCase).where(FeedbackCase.message_id.in_(message_ids)))
    return {case.message_id: case for case in rows if case.message_id is not None}


def transition_key_fingerprint(idempotency_key: str, to_status: str) -> str:
    """What a transition stores to recognise its own retry: the key bound
    to the target status, so the same key with another target is rejected
    instead of silently no-op'd. Hashed to fit the column whatever the key."""

    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:40]
    return f"{digest}:{to_status}"


def _fix_link_snapshot(case: FeedbackCase) -> dict[str, Any]:
    return {
        "linked_document_id": str(case.linked_document_id) if case.linked_document_id else None,
        "linked_min_version_no": case.linked_min_version_no,
    }


def regression_matches_fix_link(case: FeedbackCase) -> bool:
    """A passed regression gates closing only for the fix it was run against.

    The fix document being deleted (link cleared by the foreign key) or
    relinked since the run means the pass describes something else.
    """

    detail = case.regression_detail or {}
    if "linked_document_id" not in detail:
        # Recorded before document-level links: compare the pinned version.
        current = str(case.linked_document_version_id) if case.linked_document_version_id else None
        return detail.get("linked_document_version_id") == current and not (
            case.fix_changed_reason == "deleted" and case.linked_document_id is None
        )
    snapshot = _fix_link_snapshot(case)
    return (
        detail.get("linked_document_id") == snapshot["linked_document_id"]
        and detail.get("linked_min_version_no") == snapshot["linked_min_version_no"]
    )


def _question_identity(case: FeedbackCase) -> str:
    return hashlib.sha256((case.regression_question or "").strip().encode()).hexdigest()


async def stale_evidence_reason(db, case, detail) -> str | None:
    if (detail.get("mode") != "answer" or not detail.get("question_hash")
            or not detail.get("version_ids") or not detail.get("linked_version_cited")):
        return "evidence_incomplete"
    if detail["question_hash"] != _question_identity(case):
        return "evidence_question_changed"
    scope = await regression_scope(db, case)
    if not scope or sorted(map(str, scope)) != sorted(detail.get("scope_knowledge_base_ids", [])):
        return "evidence_scope_changed"
    try:
        ids = {uuid.UUID(str(v)) for v in detail["version_ids"]}
    except (TypeError, ValueError):
        return "evidence_incomplete"
    day = business_today()
    # Read version, date window and successor state in one database snapshot.
    rows = (await db.execute(
        select(DocumentVersion.id, Document.effective_from, Document.effective_until, superseded_condition(day))
        .select_from(Document)
        .join(DocumentVersion, Document.current_version_id == DocumentVersion.id)
        .where(DocumentVersion.id.in_(ids), DocumentVersion.index_status == "indexed",
               Document.knowledge_base_id.in_(scope))
    )).all()
    if {row[0] for row in rows} != ids:
        return "evidence_version_changed"
    for _, start, end, superseded in rows:
        if superseded:
            return "evidence_superseded"
        if start and start > day:
            return "evidence_not_effective"
        if end and end < day:
            return "evidence_expired"
    return None


async def transition_case(
    db: AsyncSession,
    case: FeedbackCase,
    *,
    to_status: str,
    actor_id: uuid.UUID,
    idempotency_key: str,
    reason: str = "",
    user_visible_reply: str | None = None,
) -> FeedbackCase:
    key = idempotency_key.strip()
    if not key or len(key) > 200:
        raise InvalidFeedbackCaseTransition("invalid_idempotency_key")
    applied = transition_key_fingerprint(key, to_status)
    if case.last_transition_key == applied:
        # Replay of an applied transition: same outcome, no second audit entry.
        return case
    if case.last_transition_key and case.last_transition_key.startswith(applied.split(":", 1)[0] + ":"):
        # Same key, different target: a client bug, not a retry.
        raise InvalidFeedbackCaseTransition("idempotency_key_reused")
    if to_status not in TRANSITIONS.get(case.status, frozenset()):
        raise InvalidFeedbackCaseTransition("invalid_transition")
    if to_status == "resolved" and (
        case.regression_status != "passed" or not regression_matches_fix_link(case)
    ):
        raise InvalidFeedbackCaseTransition("regression_required")
    if to_status == "resolved" and (reason_code := await stale_evidence_reason(db, case, case.regression_detail or {})):
        case.regression_status = "not_run"
        case.regression_detail = {"stale": True, "stale_reason": reason_code}
        case.regression_at = None
        await db.commit()
        raise InvalidFeedbackCaseTransition("regression_evidence_changed", stale_reason=reason_code)
    if to_status == "dismissed" and not reason.strip():
        raise InvalidFeedbackCaseTransition("dismiss_reason_required")
    previous = case.status
    if to_status in {"in_progress", "fixed"}:
        # Back to work, or a fix just declared: whatever regression ran before
        # no longer describes the state the handler is asserting.
        case.regression_status = "not_run"
        case.regression_detail = None
        case.regression_at = None
    if to_status == "resolved":
        case.resolved_at = _now()
    if user_visible_reply is not None:
        case.user_visible_reply = _redact(user_visible_reply)
        case.replied_at = _now()
    if reason.strip():
        case.handler_note = _redact(reason)
    case.regression_token = None
    case.status = to_status
    case.last_transition_key = applied
    await record_audit_log(
        db,
        actor_id=actor_id,
        action="feedback_case.transition",
        resource_type="feedback_case",
        resource_id=case.id,
        metadata={
            "from": previous,
            "to": to_status,
            "reason": _redact(reason),
            "idempotency_key": key,
            "regression_status": case.regression_status,
        },
        commit=False,
    )
    await db.commit()
    await db.refresh(case)
    return case


async def _assert_assignee(db: AsyncSession, workspace_id: uuid.UUID, assignee_id: uuid.UUID) -> None:
    user = await db.get(User, assignee_id)
    if user is None or not user.is_active or getattr(user, "is_demo", False):
        raise InvalidFeedbackCaseTransition("assignee_not_eligible")
    if user.role == "admin":
        return
    member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == assignee_id,
        )
    )
    if member is None or member.role not in MANAGE_ROLES:
        raise InvalidFeedbackCaseTransition("assignee_not_eligible")


async def _assert_linked_version(
    db: AsyncSession, case: FeedbackCase, version_id: uuid.UUID
) -> tuple[uuid.UUID, int]:
    """Return the fix version's document and version number (the floor)."""

    row = (
        await db.execute(
            select(KnowledgeBase.workspace_id, Document.id, DocumentVersion.version_no, KnowledgeBase.id, KnowledgeBase.status, DocumentVersion.publish_status)
            .join(Document, Document.knowledge_base_id == KnowledgeBase.id)
            .join(DocumentVersion, DocumentVersion.document_id == Document.id)
            .where(DocumentVersion.id == version_id)
        )
    ).first()
    if row is None or row[0] != case.workspace_id:
        raise InvalidFeedbackCaseTransition("linked_version_not_in_workspace")
    scope = case.scope_knowledge_base_ids or [case.knowledge_base_id]
    if (str(row[3]) not in {str(v) for v in scope} or row[4] != "active"
            or row[5] in {"rejected", "superseded"}):
        raise InvalidFeedbackCaseTransition("linked_version_not_in_scope")
    return row[1], int(row[2])


async def update_case(
    db: AsyncSession,
    case: FeedbackCase,
    *,
    actor_id: uuid.UUID,
    fields: dict[str, Any],
) -> FeedbackCase:
    """Apply triage fields. ``fields`` holds only the keys the caller sent, so
    an explicit ``None`` clears the assignee or the linked version."""

    changes: dict[str, Any] = {}
    if case.status in TERMINAL_STATUSES and _FROZEN_WHEN_CLOSED & set(fields):
        raise InvalidFeedbackCaseTransition("case_closed")
    if "category" in fields:
        category = str(fields["category"] or "")
        if category not in CASE_CATEGORIES:
            raise InvalidFeedbackCaseTransition("invalid_category")
        case.category = category
        changes["category"] = category
    if "assignee_id" in fields:
        assignee_id = fields["assignee_id"]
        if assignee_id is not None:
            await _assert_assignee(db, case.workspace_id, assignee_id)
        case.assignee_id = assignee_id
        changes["assignee_id"] = str(assignee_id) if assignee_id else None
    if "linked_document_version_id" in fields:
        version_id = fields["linked_document_version_id"]
        document_id: uuid.UUID | None = None
        min_version_no: int | None = None
        if version_id is not None:
            document_id, min_version_no = await _assert_linked_version(
                db, case, version_id
            )
        if version_id != case.linked_document_version_id or document_id != case.linked_document_id:
            # A regression result only speaks for the fix it ran against.
            case.regression_status = "not_run"
            case.regression_detail = None
            case.regression_at = None
            # A new link is a new fix: an earlier "fix changed" mark was about
            # the old one.
            case.fix_changed_at = None
            case.fix_changed_reason = None
        case.linked_document_version_id = version_id
        case.linked_document_id = document_id
        case.linked_min_version_no = min_version_no
        changes["linked_document_version_id"] = str(version_id) if version_id else None
        changes["linked_document_id"] = str(document_id) if document_id else None
        changes["linked_min_version_no"] = min_version_no
    if "regression_question" in fields and fields["regression_question"] is not None:
        question = str(fields["regression_question"]).strip()
        if not question or len(question) > _REGRESSION_QUESTION_MAX_CHARS:
            raise InvalidFeedbackCaseTransition("invalid_regression_question")
        question = _redact(
            question, await redaction_allowlist_for(db, case.knowledge_base_id)
        )
        if question != case.regression_question or case.regression_question_source != "manual":
            case.regression_question = question
            case.regression_question_source = "manual"
            case.regression_status = "not_run"
            case.regression_detail = None
            case.regression_at = None
            changes["regression_question"] = True
    if "handler_note" in fields and fields["handler_note"] is not None:
        case.handler_note = _redact(fields["handler_note"])
        changes["handler_note"] = True
    if "user_visible_reply" in fields and fields["user_visible_reply"] is not None:
        case.user_visible_reply = _redact(fields["user_visible_reply"])
        case.replied_at = _now()
        changes["user_visible_reply"] = True
    if not changes:
        return case
    if "regression_question" in changes or "linked_document_version_id" in changes:
        case.regression_token = None
    await record_audit_log(
        db,
        actor_id=actor_id,
        action="feedback_case.updated",
        resource_type="feedback_case",
        resource_id=case.id,
        metadata=changes,
        commit=False,
    )
    await db.commit()
    await db.refresh(case)
    return case


async def regression_scope(db: AsyncSession, case: FeedbackCase) -> list[uuid.UUID]:
    """Knowledge bases the regression re-asks: the report-time scope that is
    still active in the workspace. Removed or archived bases drop out."""

    wanted: list[uuid.UUID] = []
    for value in case.scope_knowledge_base_ids or []:
        with contextlib.suppress(ValueError, TypeError):
            wanted.append(uuid.UUID(str(value)))
    if not wanted and case.knowledge_base_id is not None:
        wanted = [case.knowledge_base_id]
    if not wanted:
        return []
    rows = await db.scalars(
        select(KnowledgeBase.id).where(
            KnowledgeBase.id.in_(wanted),
            KnowledgeBase.workspace_id == case.workspace_id,
            KnowledgeBase.status == "active",
        )
    )
    active = set(rows)
    return [kb_id for kb_id in wanted if kb_id in active]


def _candidate_locator(candidate: Any) -> dict[str, Any]:
    return {
        "chunk_id": str(candidate.chunk_id),
        "document_id": str(candidate.document_id),
        "document_version_id": str(candidate.document_version_id),
        "knowledge_base_id": str(candidate.knowledge_base_id),
        "seq": int(candidate.seq),
        "page_from": int(candidate.page_from or 0),
        "heading_path": candidate.heading_path or "",
        "score": round(float(candidate.score or 0.0), 6),
        "neighbor_of": (
            str(candidate.neighbor_of) if getattr(candidate, "neighbor_of", None) else None
        ),
    }


def evaluate_regression(
    *,
    mode: str,
    linked_version_id: uuid.UUID | None,
    verification: Any | None,
    candidates: list[Any],
    linked_document_id: uuid.UUID | None = None,
    linked_min_version_no: int | None = None,
    version_numbers: dict[str, tuple[str, int]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Decide the regression outcome. Pure, so the gate can be tested without
    providers.

    ``answer`` passes only when the verifier accepted the new answer and a
    cited source is the linked fix document at the linked version or later
    (any cited source when nothing is linked). ``version_numbers`` maps a
    candidate version id to its ``(document id, version number)``; the caller
    looks it up. ``retrieval`` never passes: it can only show that the fix is
    retrievable (``pending``) or that it is not (``failed``).
    """

    linked = str(linked_version_id) if linked_version_id else None
    document = str(linked_document_id) if linked_document_id else None
    numbers = version_numbers or {}
    link = {
        "linked_document_version_id": linked,
        "linked_document_id": document,
        "linked_min_version_no": linked_min_version_no,
    }

    def fixes(candidate: Any) -> bool:
        version = str(candidate.document_version_id)
        if document is None:
            return linked is None or version == linked
        located = numbers.get(version)
        return (
            located is not None
            and located[0] == document
            and (linked_min_version_no is None or located[1] >= linked_min_version_no)
        )

    if mode == "retrieval":
        hits = [candidate for candidate in candidates if getattr(candidate, "neighbor_of", None) is None]
        linked_hit = any(fixes(candidate) for candidate in hits) if (linked or document) else bool(hits)
        detail = {
            "mode": "retrieval",
            "candidates": [_candidate_locator(candidate) for candidate in hits[:_REGRESSION_CANDIDATE_LIMIT]],
            "candidate_count": len(hits),
            **link,
            "linked_version_hit": linked_hit,
        }
        return ("pending" if linked_hit else "failed"), detail
    if verification is None:
        return "failed", {"mode": "answer", "verification_status": None, **link}
    failure = str(verification.reason or "")
    degraded = str(getattr(verification, "degraded_reason", None) or "")
    if failure in _INFRASTRUCTURE_REASONS or degraded in _INFRASTRUCTURE_REASONS:
        return "not_run", {
            "mode": "answer",
            "verification_status": verification.status,
            "verification_reason": failure,
            "infrastructure_failure": degraded or failure,
            **link,
        }
    cited = list(verification.citations or [])
    linked_hit = any(fixes(candidate) for candidate in cited) if (linked or document) else bool(cited)
    supported = verification.status == "supported"
    detail = {
        "mode": "answer",
        "verification_status": verification.status,
        "verification_reason": verification.reason,
        "coverage": verification.coverage,
        "confidence": round(float(verification.confidence or 0.0), 4),
        "verification_mode": getattr(verification, "verification_mode", None),
        "cited": [_candidate_locator(candidate) for candidate in cited[:_REGRESSION_CANDIDATE_LIMIT]],
        **link,
        "linked_version_cited": linked_hit,
        "answer_chars": len(verification.answer or ""),
    }
    return ("passed" if supported and linked_hit else "failed"), detail


def replay_question(case: FeedbackCase) -> str:
    """The question a regression or an evaluation case re-asks (W-03)."""

    if case.regression_question_source == "needs_completion":
        raise InvalidFeedbackCaseTransition("regression_question_needs_completion")
    question = (case.regression_question or "").strip()
    if not question:
        raise InvalidFeedbackCaseTransition("regression_question_unavailable")
    return question


async def _version_numbers(db: AsyncSession, candidates: list[Any]) -> dict[str, tuple[str, int]]:
    version_ids: list[uuid.UUID] = []
    for candidate in candidates:
        with contextlib.suppress(AttributeError, ValueError, TypeError):
            version_ids.append(uuid.UUID(str(candidate.document_version_id)))
    if not version_ids:
        return {}
    result = await db.execute(
        select(DocumentVersion.id, DocumentVersion.document_id, DocumentVersion.version_no).where(
            DocumentVersion.id.in_(list(dict.fromkeys(version_ids)))
        )
    )
    return {str(row[0]): (str(row[1]), int(row[2])) for row in result.all()}


async def run_case_regression(
    db: AsyncSession,
    case: FeedbackCase,
    *,
    mode: str,
    runtime_settings: dict[str, Any],
    engine: RagExecutionEngine,
    actor_id: uuid.UUID,
) -> FeedbackCase:
    """Re-ask the reported question against the served content and record the
    outcome. The case status only moves between ``fixed`` and
    ``regression_failed``; everything else is the handler's decision."""

    if isinstance(db, AsyncSession):
        await db.refresh(case, with_for_update=True)
    if case.status not in REGRESSION_ALLOWED_STATUSES:
        raise InvalidFeedbackCaseTransition("regression_not_allowed")
    question = replay_question(case)
    if case.fix_changed_reason == "deleted" and case.linked_document_id is None:
        # The fix document is gone: re-running against "any cited source"
        # would pass on unrelated content. The handler links a new fix first.
        raise InvalidFeedbackCaseTransition("fix_link_required")
    kb_ids = await regression_scope(db, case)
    if not kb_ids:
        raise InvalidFeedbackCaseTransition("regression_scope_unavailable")
    # What the result will describe. The row is unlocked during provider
    # I/O, so this is re-checked under a lock before anything is written.
    status_before = case.status
    linked_before = case.linked_document_version_id
    link_before = _fix_link_snapshot(case)
    question_before = case.regression_question
    token = uuid.uuid4()
    case.regression_token = token
    case.regression_status = "not_run"
    case.regression_detail = None
    case.regression_at = None
    await db.commit()

    verification = None
    candidates: list[Any] = []
    if mode == "retrieval":
        candidates = await retrieve_many(
            db,
            [question],
            kb_ids,
            query_for_rerank=question,
            runtime_settings=runtime_settings,
        )
    else:
        request = RagExecutionRequest(
            db=db,
            question=question,
            kb_ids=kb_ids,
            history=[],
            memories=[],
            runtime_settings=runtime_settings,
        )
        completed: RagCompleted | None = None
        async with contextlib.aclosing(engine.stream(request)) as events:
            async for event in events:
                if isinstance(event, RagCompleted):
                    completed = event
        if completed is not None:
            verification = completed.verification
            candidates = list(completed.candidates)
    if db.in_transaction():
        # Retrieval may have autobegun a read transaction on this session;
        # end it without expiring the loaded case.
        await db.commit()

    locked = await db.scalar(
        select(FeedbackCase)
        .where(FeedbackCase.id == case.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise InvalidFeedbackCaseTransition("feedback_case_gone")
    case = locked
    if case.regression_token != token:
        raise InvalidFeedbackCaseTransition("regression_superseded")
    case.regression_token = None
    outcome, detail = evaluate_regression(
        mode=mode,
        linked_version_id=linked_before,
        linked_document_id=(
            uuid.UUID(link_before["linked_document_id"]) if link_before["linked_document_id"] else None
        ),
        linked_min_version_no=link_before["linked_min_version_no"],
        version_numbers=(
            await _version_numbers(db, [*candidates, *getattr(verification, "citations", [])])
            if link_before["linked_document_id"]
            else {}
        ),
        verification=verification,
        candidates=candidates,
    )
    detail["scope_knowledge_base_ids"] = [str(kb_id) for kb_id in kb_ids]
    detail["question_source"] = case.regression_question_source
    detail["question_hash"] = _question_identity(case)
    detail["business_date"] = business_today().isoformat()
    detail["version_ids"] = sorted({str(c.document_version_id)
                                    for c in getattr(verification, "citations", []) or []})
    if (
        case.status != status_before
        or case.linked_document_version_id != linked_before
        or _fix_link_snapshot(case) != link_before
        or case.regression_question != question_before
    ):
        # Someone changed the case while the providers were running: the
        # result describes a state that no longer exists and must not gate.
        outcome = "not_run"
        detail["stale"] = True
        detail["stale_reason"] = "case_changed_during_regression"
    elif outcome == "passed" and (reason_code := await stale_evidence_reason(db, case, detail)):
        outcome = "not_run"
        detail.update(stale=True, stale_reason=reason_code)
    previous = case.status
    case.regression_status = outcome
    case.regression_detail = detail
    case.regression_at = _now()
    if outcome == "failed" and case.status == "fixed":
        case.status = "regression_failed"
    elif outcome == "passed" and case.status == "regression_failed":
        case.status = "fixed"
    await record_audit_log(
        db,
        actor_id=actor_id,
        action="feedback_case.regression",
        resource_type="feedback_case",
        resource_id=case.id,
        metadata={
            "mode": mode,
            "outcome": outcome,
            "from": previous,
            "to": case.status,
            "linked_document_version_id": detail.get("linked_document_version_id"),
        },
        commit=False,
    )
    await db.commit()
    await db.refresh(case)
    return case


async def create_eval_question_for_case(
    db: AsyncSession,
    case: FeedbackCase,
    *,
    knowledge_base_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> EvalQuestion:
    """Turn the reported question into a pending evaluation case. It enters
    the knowledge base's live suite, never a frozen baseline."""

    question = replay_question(case)
    if case.linked_eval_question_id is not None:
        existing = await db.get(EvalQuestion, case.linked_eval_question_id)
        if existing is not None:
            if existing.knowledge_base_id != knowledge_base_id:
                raise InvalidFeedbackCaseTransition("eval_target_mismatch")
            return existing
    expected_doc_id = case.linked_document_id
    if expected_doc_id is None and case.linked_document_version_id is not None:
        expected_doc_id = await db.scalar(
            select(DocumentVersion.document_id).where(
                DocumentVersion.id == case.linked_document_version_id
            )
        )
    if expected_doc_id and not await db.scalar(select(Document.id).where(
            Document.id == expected_doc_id, Document.knowledge_base_id == knowledge_base_id)):
        raise InvalidFeedbackCaseTransition("eval_target_mismatch")
    eval_question = EvalQuestion(
        knowledge_base_id=knowledge_base_id,
        question=question,
        question_type="text",
        case_id=f"feedback-case:{case.id}",
        suite_name=EVAL_SUITE_NAME,
        expected_doc_id=expected_doc_id,
    )
    db.add(eval_question)
    await db.flush()
    case.linked_eval_question_id = eval_question.id
    await record_audit_log(
        db,
        actor_id=actor_id,
        action="feedback_case.eval_question_created",
        resource_type="feedback_case",
        resource_id=case.id,
        metadata={
            "eval_question_id": str(eval_question.id),
            "knowledge_base_id": str(knowledge_base_id),
        },
        commit=False,
    )
    await db.commit()
    await db.refresh(eval_question)
    await db.refresh(case)
    return eval_question
