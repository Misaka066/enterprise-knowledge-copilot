"""Opt-in scoring feasibility checks for the offline evaluation harness.

Deadlines use the pacer's monotonic clock. The harness still owns cancellation
with ``asyncio.timeout``: this module rejects an impossible pacing lower bound,
not an estimate of model latency or retries.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.evaluation.provider_pacing import EvaluationRequestPacer


SCORING_BUDGET_ERROR_CODE = "eval_scoring_budget_exhausted"


class ScoringDeadlineExceeded(RuntimeError):
    """The remaining no-retry Judge calls cannot fit before the deadline."""

    code = SCORING_BUDGET_ERROR_CODE

    def __init__(self, diagnostics: dict[str, Any]) -> None:
        super().__init__(self.code)
        self.diagnostics = deepcopy(diagnostics)


def plan_judge_calls(
    *, answer: str, candidates: list, cited: list,
    expected_ids: set[str] | None, expected_answer: str | None,
) -> dict[str, int]:
    """Count the actual metric branches, preserving duplicate citation edges.

    Reuse the scorer's parser: faithfulness filters short claims, whereas
    citation support accepts any nonempty claim and checks each valid marker.
    This is a no-retry plan, not a change to either provider retry policy.
    """
    from app.rag.claim_split import split_claim_segments
    from app.rag.eval_metrics import split_claims

    citation_edges = sum(
        0 <= value - 1 < len(candidates)
        for claim in split_claim_segments(answer)
        for value in claim.citation_values
    )
    return {
        "faithfulness": len(split_claims(answer)),
        "answer_relevancy": int(bool((answer or "").strip())),
        "context_precision": len(candidates) if not expected_ids else 0,
        "expected_chunk_citation_accuracy": len(cited) if not expected_ids else 0,
        "citation_accuracy": citation_edges,
        "citation_coverage": 0,
        # Joint correctness/refusal assessment also judges unlabelled answers.
        "answer_correctness": 1,
    }


@dataclass
class ScoringDeadline:
    case_deadline: float
    budget_day_deadline: float
    pacer: EvaluationRequestPacer
    request_id: str
    diagnostics: dict[str, Any]
    clock: Callable[[], float]
    record_offset: int
    checks: list[dict[str, Any]] = field(default_factory=list)

    @property
    def deadline(self) -> float:
        return min(self.case_deadline, self.budget_day_deadline)

    def snapshot(self) -> dict[str, Any]:
        return deepcopy(self.diagnostics)

    def check_remaining_calls(
        self, calls_by_metric: dict[str, int], *,
        completed_metrics: Collection[str] = (), phase: str = "pre_judge",
    ) -> dict[str, Any]:
        now = self.clock()
        remaining_calls = {
            name: count for name, count in calls_by_metric.items()
            if name not in completed_metrics
        }
        count = sum(remaining_calls.values())
        available = max(0.0, self.deadline - now)
        minimum_wait = self.pacer.minimum_wait_seconds(count, now=now)
        # Starting the final request exactly at the deadline cannot complete
        # within it. Zero-call deterministic metrics need no model admission.
        impossible = count > 0 and minimum_wait >= available
        check = {
            "phase": phase,
            "remaining_calls_by_metric": remaining_calls,
            "remaining_no_retry_model_calls": count,
            "remaining_seconds": available,
            "pacing_debt_seconds": max(0.0, self.pacer.next_at - now),
            "minimum_pacing_wait_seconds": minimum_wait,
            "http_attempts_so_far": len(self.pacer.records) - self.record_offset,
            "status": "insufficient_time" if impossible else "fits_pacing_lower_bound",
        }
        if not self.checks:
            self.diagnostics.update(
                calls_by_metric=dict(calls_by_metric),
                planned_no_retry_judge_calls=sum(calls_by_metric.values()),
                http_attempts_before_scoring=check["http_attempts_so_far"],
            )
        self.checks.append(check)
        self.diagnostics.update(
            request_id=self.request_id,
            case_deadline=self.case_deadline,
            budget_day_deadline=self.budget_day_deadline,
            effective_deadline=self.deadline,
            deadline_source=(
                "budget_day" if self.budget_day_deadline <= self.case_deadline else "case"
            ),
            lower_bound_excludes_model_latency_and_retries=True,
            **check,
            checks=deepcopy(self.checks),
        )
        if impossible:
            self.diagnostics["failure_reason"] = SCORING_BUDGET_ERROR_CODE
            raise ScoringDeadlineExceeded(self.diagnostics)
        return self.snapshot()


_current_deadline: ContextVar[ScoringDeadline | None] = ContextVar(
    "evaluation_scoring_deadline", default=None,
)


def get_scoring_deadline() -> ScoringDeadline | None:
    return _current_deadline.get()


@contextmanager
def use_scoring_deadline(
    *, case_deadline: float, budget_day_deadline: float,
    pacer: EvaluationRequestPacer, request_id: str,
    diagnostics: dict[str, Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> Iterator[ScoringDeadline]:
    """Bind absolute monotonic deadlines for one case; default HTTP is unchanged.

    ``diagnostics`` is filled in place for the harness, including on failure.
    The caller supplies the 900-second case timeout and the day's earlier bound.
    The optional clock must use the same epoch as the deadlines and pacer.
    """
    if not all(math.isfinite(value) for value in (case_deadline, budget_day_deadline)):
        raise ValueError("scoring_deadlines_must_be_finite")
    if not isinstance(request_id, str) or not request_id.strip():
        raise ValueError("scoring_deadline_request_id_required")
    scope = ScoringDeadline(
        case_deadline=case_deadline, budget_day_deadline=budget_day_deadline,
        pacer=pacer, request_id=request_id,
        diagnostics=diagnostics if diagnostics is not None else {},
        clock=clock or pacer.clock, record_offset=len(pacer.records),
    )
    token = _current_deadline.set(scope)
    try:
        yield scope
    finally:
        _current_deadline.reset(token)
