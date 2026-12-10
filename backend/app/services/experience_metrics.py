"""Experience metrics with explicit denominators (O-03).

Pure bucketing over rows the endpoint already fetched, so every rate can be
tested without a database and the endpoint stays a thin query layer.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from statistics import median
from typing import Any

from app.schemas.chat import (
    BusinessOutcome,
    FeedbackCoverage,
    MetricRatio,
    ResolutionBreakdown,
)

TERMINAL_CASE_STATUSES = frozenset({"resolved", "dismissed"})
# Ticket states an adapter reports once the requester's problem is closed.
RESOLVED_TICKET_STATUSES = frozenset({"resolved", "closed", "done"})


def ratio(numerator: int, denominator: int) -> MetricRatio:
    return MetricRatio(
        numerator=int(numerator),
        denominator=int(denominator),
        rate=(numerator / denominator) if denominator else None,
    )


@dataclass(frozen=True)
class AnswerRow:
    message_id: Any
    verification_status: str | None
    verification_reason: str | None
    latency_ms: int


@dataclass(frozen=True)
class FeedbackRow:
    message_id: Any
    kind: str
    rating: str | None


@dataclass(frozen=True)
class CaseRow:
    message_id: Any
    status: str


@dataclass(frozen=True)
class AnswerMetrics:
    question_count: int
    verified: MetricRatio
    no_context: MetricRatio
    helpful: MetricRatio
    coverage: FeedbackCoverage
    resolution: ResolutionBreakdown
    median_latency_ms: int


def answer_metrics(
    answers: Iterable[AnswerRow],
    feedbacks: Iterable[FeedbackRow],
    cases: Iterable[CaseRow],
) -> AnswerMetrics:
    rows = list(answers)
    total = len(rows)
    verified = sum(row.verification_status == "supported" for row in rows)
    no_context = sum(row.verification_reason == "no_context" for row in rows)
    latencies = [max(0, int(row.latency_ms or 0)) for row in rows]

    # helpful only counts answer ratings; issue reports are a different
    # population and never enter this denominator.
    ratings: list[str | None] = []
    reports = 0
    feedback_by_message: dict[Any, list[FeedbackRow]] = {}
    for feedback in feedbacks:
        feedback_by_message.setdefault(feedback.message_id, []).append(feedback)
        if feedback.kind == "answer_rating":
            ratings.append(feedback.rating)
        elif feedback.kind == "issue_report":
            reports += 1
    case_by_message = {case.message_id: case for case in cases}

    resolution = ResolutionBreakdown(answers=total)
    covered = 0
    for row in rows:
        case = case_by_message.get(row.message_id)
        row_feedback = feedback_by_message.get(row.message_id, [])
        if row_feedback:
            covered += 1
        if case is not None:
            if case.status == "resolved":
                resolution.resolved += 1
            elif case.status == "dismissed":
                resolution.dismissed += 1
            else:
                resolution.reported_unresolved += 1
            continue
        if not row_feedback:
            resolution.unknown += 1
            continue
        latest = row_feedback[-1]
        if latest.kind == "answer_rating" and latest.rating == "useful":
            resolution.rated_useful += 1
        elif latest.kind == "answer_rating":
            resolution.rated_not_useful += 1
        else:
            # A report whose case was never opened (demo turns): still unresolved.
            resolution.reported_unresolved += 1

    return AnswerMetrics(
        question_count=total,
        verified=ratio(verified, total),
        no_context=ratio(no_context, total),
        helpful=ratio(ratings.count("useful"), len(ratings)),
        coverage=FeedbackCoverage(
            answers=total,
            ratings=len(ratings),
            reports=reports,
            covered=covered,
            rate=(covered / total) if total else None,
        ),
        resolution=resolution,
        median_latency_ms=int(median(latencies)) if latencies else 0,
    )


def business_outcome(agent_statuses: Iterable[str], ticket_statuses: Iterable[str]) -> BusinessOutcome:
    runs = list(agent_statuses)
    completed = runs.count("completed")
    tickets = [str(value or "").strip().lower() for value in ticket_statuses]
    confirmed = sum(value in RESOLVED_TICKET_STATUSES for value in tickets)
    open_tickets = len(tickets) - confirmed
    return BusinessOutcome(
        runs=len(runs),
        completed_runs=completed,
        confirmed_resolved=confirmed,
        open=open_tickets,
        # Completed runs that left no ticket record have no observable outcome.
        unknown=max(0, completed - len(tickets)),
    )
