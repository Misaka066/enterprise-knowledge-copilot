"""Online answer-quality sampling (Q-12).

Once a day the worker draws a fixed share of the previous day's delivered,
cited answers (D-08: 1%, at most 20 a day; demo conversations excluded) and
has the offline evaluation judge score each one:

- ``faithfulness``: share of the answer's claims supported by the cited chunks;
- ``citation_accuracy``: share of claim-to-citation links the chunk supports;
- ``answer_relevancy``: whether the answer addresses the question (0/1).

The judge must come from a different model family than the platform's answer
model; otherwise the run is skipped rather than recorded as independent. A
sample below ``quality_sample_min_score`` on faithfulness or citation support,
or judged off-topic, opens a feedback case (``source_kind='quality_sample'``,
no feedback row) so it reaches the same queue as user reports.

Selection is a hash of the message id, so a re-run of the same day picks the
same answers and never samples an answer twice. Snapshots are redacted with
the knowledge base's allowlist, like feedback cases, and cited evidence is
referenced by chunk id and content hash only.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import and_, delete, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.evaluation.provenance import model_family
from app.ingestion.redaction import redact_text_value
from app.models.chunk import Chunk
from app.models.conversation import Citation, Conversation, Message
from app.models.feedback import FeedbackCase
from app.models.quality_sample import QualitySample
from app.observability.budget import ModelBudgetExceededError, shanghai_budget_date
from app.observability.execution_meter import use_execution_meter
from app.rag.eval_metrics import answer_relevancy, citation_support_accuracy, faithfulness
from app.services.chat_service import load_conversation_scope
from app.services.eval_service import EvalJudgeConfigurationError, attach_judge_runtime, independent_judge_runtime
from app.services.feedback_case_service import (
    TERMINAL_STATUSES,
    _citation_locators,
    _question_for,
    _regression_question_for,
)
from app.services.redaction_policy import redaction_allowlist_for
from app.services.settings_service import get_effective_settings

SHANGHAI = timezone(timedelta(hours=8))
LOW_SCORE_REASON = "low_quality_score"
# Judge calls per sample: one per claim for faithfulness and per citation link
# for citation support, plus relevancy. Generous; the meter only counts.
_CALLS_PER_SAMPLE = 40


def sample_fraction(message_id: uuid.UUID | str) -> float:
    """Where a message falls in [0, 1): stable across runs and processes."""

    digest = hashlib.sha256(f"quality-sample:{message_id}".encode()).hexdigest()
    return int(digest[:12], 16) / float(16**12)


def select_for_sampling(message_ids: list[uuid.UUID], *, rate: float, cap: int) -> list[uuid.UUID]:
    """The ids under ``rate``, lowest fraction first, at most ``cap``."""

    chosen = sorted((sample_fraction(item), str(item), item) for item in message_ids)
    return [item for fraction, _, item in chosen if fraction < rate][: max(0, cap)]


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """UTC-naive bounds of an Asia/Shanghai day (``messages.created_at`` is naive UTC)."""

    start = datetime.combine(day, time.min, tzinfo=SHANGHAI).astimezone(timezone.utc)
    return start.replace(tzinfo=None), (start + timedelta(days=1)).replace(tzinfo=None)


def low_score_reasons(scores: dict[str, float | None], *, min_score: float) -> list[str]:
    reasons = []
    if scores.get("faithfulness") is not None and scores["faithfulness"] < min_score:
        reasons.append("faithfulness_low")
    if scores.get("citation_accuracy") is not None and scores["citation_accuracy"] < min_score:
        reasons.append("citation_support_low")
    if scores.get("answer_relevancy") is not None and scores["answer_relevancy"] < 1:
        reasons.append("off_topic")
    return reasons


def _redact(value: str | None, allowlist) -> str:
    text = (value or "").strip()
    return redact_text_value(text, allowlist)[0] if text else ""


async def _candidate_ids(db: AsyncSession, day: date) -> list[uuid.UUID]:
    start, end = day_bounds(day)
    cited = exists().where(Citation.message_id == Message.id)
    sampled = exists().where(QualitySample.message_id == Message.id)
    rows = await db.scalars(
        select(Message.id)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Message.role == "assistant",
            Message.message_kind == "chat",
            Message.created_at >= start,
            Message.created_at < end,
            Conversation.demo_session_id.is_(None),
            cited,
            ~sampled,
        )
    )
    return list(rows)


async def _evidence(db: AsyncSession, message_id: uuid.UUID) -> tuple[list[Any], list[dict[str, Any]]] | None:
    """Cited chunks in citation order; None when any of them is gone."""

    rows = list(
        await db.scalars(
            select(Citation).where(Citation.message_id == message_id).order_by(Citation.created_at.asc())
        )
    )
    candidates, references = [], []
    for row in rows:
        chunk = await db.get(Chunk, row.chunk_id) if row.chunk_id else None
        if chunk is None:
            return None
        candidates.append(SimpleNamespace(content=chunk.content, chunk_id=chunk.id))
        references.append({
            "chunk_id": str(chunk.id),
            "content_sha256": hashlib.sha256(chunk.content.encode("utf-8")).hexdigest(),
        })
    return candidates, references


async def _open_case(
    db: AsyncSession,
    *,
    message: Message,
    conversation: Conversation,
    question_text: str,
    answer_text: str,
    allowlist,
    scores: dict[str, float | None],
    reasons: list[str],
) -> FeedbackCase:
    scope = await load_conversation_scope(db, conversation)
    regression_question, regression_source = await _regression_question_for(
        db, message, question_text, allowlist
    )
    summary = "，".join(
        f"{name}={value:.2f}" for name, value in scores.items() if isinstance(value, (int, float))
    )
    case = FeedbackCase(
        feedback_id=None,
        workspace_id=conversation.workspace_id,
        knowledge_base_id=conversation.knowledge_base_id,
        scope_knowledge_base_ids=[str(kb_id) for kb_id in scope],
        conversation_id=conversation.id,
        message_id=message.id,
        reporter_id=None,
        source_kind="quality_sample",
        reporter_reason=LOW_SCORE_REASON,
        reporter_comment=f"线上抽检：{'、'.join(reasons)}（{summary}）",
        question_text=question_text,
        regression_question=regression_question,
        regression_question_source=regression_source,
        answer_text=answer_text,
        verification_status=message.verification_status,
        verification_reason=message.verification_reason,
        citations=await _citation_locators(db, message.id),
        status="open",
        category="",
    )
    db.add(case)
    await db.flush()
    return case


async def _score_message(
    db: AsyncSession,
    message: Message,
    conversation: Conversation,
    *,
    day: date,
    judge: dict[str, Any],
    now: datetime,
) -> QualitySample:
    allowlist = await redaction_allowlist_for(db, conversation.knowledge_base_id)
    standalone = (message.standalone_question or "").strip()
    question = standalone if message.question_resolution == "planned" and standalone else await _question_for(db, message)
    question_text = _redact(question, allowlist)
    answer_text = _redact(message.content, allowlist)
    sample = QualitySample(
        id=uuid.uuid4(),
        message_id=message.id,
        workspace_id=conversation.workspace_id,
        knowledge_base_id=conversation.knowledge_base_id,
        conversation_id=conversation.id,
        sample_date=day,
        question_text=question_text,
        answer_text=answer_text,
        judge_provider=str(judge.get("llm_provider") or ""),
        judge_model=str(judge.get("llm_model") or ""),
        expires_at=now + timedelta(days=settings.quality_sample_retention_days),
    )
    evidence = await _evidence(db, message.id)
    if evidence is None:
        sample.status = "context_missing"
        return sample
    candidates, references = evidence
    sample.citations = references
    context = "\n\n".join(f"[{index}] {item.content}" for index, item in enumerate(candidates, start=1))
    with use_execution_meter(call_limit=_CALLS_PER_SAMPLE) as meter:
        try:
            scores = {
                "faithfulness": await faithfulness(answer_text, context, judge, strict=True),
                "citation_accuracy": await citation_support_accuracy(answer_text, candidates, judge, strict=True),
                "answer_relevancy": await answer_relevancy(question_text, answer_text, judge, strict=True),
            }
        except ModelBudgetExceededError:
            raise
        except Exception as exc:  # noqa: BLE001 - one failed judge call only fails this sample
            sample.status = "judge_failed"
            sample.error_code = (getattr(exc, "code", None) or str(exc) or type(exc).__name__)[:64]
            sample.judge_cost = meter.summary().cost
            return sample
        sample.judge_cost = meter.summary().cost
    sample.status = "scored"
    sample.scores = scores
    reasons = low_score_reasons(scores, min_score=settings.quality_sample_min_score)
    sample.low_score = bool(reasons)
    sample.low_score_reasons = reasons
    if reasons:
        case = await _open_case(
            db, message=message, conversation=conversation, question_text=question_text,
            answer_text=answer_text, allowlist=allowlist, scores=scores, reasons=reasons,
        )
        sample.feedback_case_id = case.id
    return sample


async def sample_answer_quality(
    db: AsyncSession,
    *,
    day: date | None = None,
    now: datetime | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Sample and score one day's answers (default: yesterday, Asia/Shanghai).

    ``force`` runs even with the switch off; only an operator's manual run
    passes it. Idempotent per day: the daily cap counts what is already stored.
    """

    if not (settings.quality_sampling_enabled or force):
        return {"status": "disabled"}
    now = now or datetime.now(timezone.utc)
    day = day or shanghai_budget_date(now) - timedelta(days=1)
    runtime = await get_effective_settings(db)
    try:
        runtime = await attach_judge_runtime(db, runtime)
        judge = independent_judge_runtime(runtime)
    except EvalJudgeConfigurationError as exc:
        return {"status": "judge_not_configured", "reason": str(exc)}
    answer_model = str(runtime.get("llm_model") or "")
    if model_family(str(judge.get("llm_model") or "")) == model_family(answer_model):
        return {"status": "judge_not_independent", "judge_model": judge.get("llm_model"),
                "answer_model": answer_model}

    already = int(await db.scalar(
        select(func.count()).select_from(QualitySample).where(QualitySample.sample_date == day)
    ) or 0)
    remaining = max(0, settings.quality_sample_daily_cap - already)
    candidates = await _candidate_ids(db, day)
    chosen = select_for_sampling(candidates, rate=settings.quality_sample_rate, cap=remaining)
    summary: dict[str, Any] = {
        "status": "completed", "day": day.isoformat(), "candidates": len(candidates),
        "already_sampled": already, "sampled": 0, "scored": 0, "low_score": 0,
        "cases_opened": 0, "judge_failed": 0, "context_missing": 0, "judge_cost": 0.0,
    }
    for message_id in chosen:
        message = await db.get(Message, message_id)
        conversation = await db.get(Conversation, message.conversation_id) if message else None
        if message is None or conversation is None:
            continue
        try:
            sample = await _score_message(db, message, conversation, day=day, judge=judge, now=now)
        except ModelBudgetExceededError as exc:
            await db.rollback()
            summary["status"] = "budget_exhausted"
            summary["reason"] = getattr(exc, "code", None) or str(exc)
            break
        db.add(sample)
        await db.commit()
        summary["sampled"] += 1
        summary[sample.status] = summary.get(sample.status, 0) + 1
        summary["low_score"] += int(sample.low_score)
        summary["cases_opened"] += int(sample.feedback_case_id is not None)
        summary["judge_cost"] += float(sample.judge_cost or 0)
    summary["judge_cost"] = round(summary["judge_cost"], 6)
    return summary


async def delete_expired_quality_samples(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Delete samples past ``expires_at``; a sample behind an active case stays
    until the retention period after the case closed (as traces do, D-11)."""

    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=settings.quality_sample_retention_days)
    held = (
        select(FeedbackCase.id)
        .where(
            FeedbackCase.id == QualitySample.feedback_case_id,
            or_(
                FeedbackCase.status.notin_(TERMINAL_STATUSES),
                FeedbackCase.resolved_at > cutoff,
                and_(
                    FeedbackCase.resolved_at.is_(None),
                    FeedbackCase.updated_at > cutoff.astimezone(timezone.utc).replace(tzinfo=None),
                ),
            ),
        )
        .exists()
    )
    result = await db.execute(delete(QualitySample).where(QualitySample.expires_at < now, ~held))
    await db.commit()
    return int(result.rowcount or 0)
