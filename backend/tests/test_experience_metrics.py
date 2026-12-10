"""O-03: every rate carries its denominator; silence is never success."""

import unittest
import uuid
from datetime import date
from types import SimpleNamespace

from app.api.v1.eval import _window_bounds, experience_metrics
from app.services.experience_metrics import (
    AnswerRow,
    CaseRow,
    FeedbackRow,
    answer_metrics,
    business_outcome,
    ratio,
)


def _answers(count: int, **overrides) -> list[AnswerRow]:
    return [
        AnswerRow(
            message_id=uuid.uuid4(),
            verification_status=overrides.get("verification_status", "supported"),
            verification_reason=overrides.get("verification_reason", "valid_citation"),
            latency_ms=overrides.get("latency_ms", 100),
        )
        for _ in range(count)
    ]


class RatioTest(unittest.TestCase):
    def test_empty_denominator_yields_null_rate(self) -> None:
        empty = ratio(0, 0)
        self.assertIsNone(empty.rate)
        self.assertEqual(0, empty.denominator)
        half = ratio(1, 2)
        self.assertEqual(0.5, half.rate)


class AnswerMetricsTest(unittest.TestCase):
    def test_unconfirmed_answer_with_candidates_is_not_counted_as_empty_retrieval(self):
        metrics = answer_metrics(
            _answers(1, verification_status="unsupported", verification_reason="answer_not_grounded"),
            [], [],
        )
        self.assertEqual(0, metrics.no_context.numerator)
        self.assertEqual(1, metrics.no_context.denominator)

    def test_every_answer_lands_in_exactly_one_resolution_bucket(self) -> None:
        resolved, unresolved, dismissed, useful, silent_down, unknown, refused = _answers(7)
        refused = AnswerRow(refused.message_id, "unsupported", "no_context", 40)
        metrics = answer_metrics(
            [resolved, unresolved, dismissed, useful, silent_down, unknown, refused],
            [
                FeedbackRow(resolved.message_id, "issue_report", None),
                FeedbackRow(unresolved.message_id, "answer_rating", "not_useful"),
                FeedbackRow(dismissed.message_id, "issue_report", None),
                FeedbackRow(useful.message_id, "answer_rating", "useful"),
                FeedbackRow(silent_down.message_id, "answer_rating", "not_useful"),
                FeedbackRow(refused.message_id, "issue_report", None),
            ],
            [
                CaseRow(resolved.message_id, "resolved"),
                CaseRow(unresolved.message_id, "in_progress"),
                CaseRow(dismissed.message_id, "dismissed"),
                CaseRow(refused.message_id, "fixed"),
            ],
        )
        buckets = metrics.resolution
        self.assertEqual(7, buckets.answers)
        self.assertEqual(1, buckets.resolved)
        self.assertEqual(2, buckets.reported_unresolved)
        self.assertEqual(1, buckets.dismissed)
        self.assertEqual(1, buckets.rated_useful)
        self.assertEqual(1, buckets.rated_not_useful)
        self.assertEqual(1, buckets.unknown)
        self.assertEqual(
            buckets.answers,
            buckets.resolved
            + buckets.reported_unresolved
            + buckets.dismissed
            + buckets.rated_useful
            + buckets.rated_not_useful
            + buckets.unknown,
        )
        # Verified = verifier accepted, regardless of what users said later.
        self.assertEqual(6, metrics.verified.numerator)
        self.assertEqual(7, metrics.verified.denominator)
        self.assertEqual(1, metrics.no_context.numerator)
        # Helpful only over ratings: 1 useful of 3 ratings; reports stay out.
        self.assertEqual(1, metrics.helpful.numerator)
        self.assertEqual(3, metrics.helpful.denominator)
        self.assertEqual(3, metrics.coverage.ratings)
        self.assertEqual(3, metrics.coverage.reports)
        self.assertEqual(6, metrics.coverage.covered)
        self.assertAlmostEqual(6 / 7, metrics.coverage.rate)

    def test_no_feedback_means_unknown_not_success(self) -> None:
        answers = _answers(3)
        metrics = answer_metrics(answers, [], [])
        self.assertEqual(3, metrics.resolution.unknown)
        self.assertEqual(0, metrics.resolution.resolved)
        self.assertIsNone(metrics.helpful.rate)
        self.assertEqual(0, metrics.helpful.denominator)
        self.assertEqual(0.0, metrics.coverage.rate)

    def test_empty_workspace(self) -> None:
        metrics = answer_metrics([], [], [])
        self.assertEqual(0, metrics.question_count)
        self.assertIsNone(metrics.verified.rate)
        self.assertIsNone(metrics.coverage.rate)
        self.assertEqual(0, metrics.median_latency_ms)


class BusinessOutcomeTest(unittest.TestCase):
    def test_only_confirmed_tickets_count_as_resolved(self) -> None:
        outcome = business_outcome(
            ["completed", "completed", "completed", "failed", "pending"],
            ["open", "Resolved", "in_progress"],
        )
        self.assertEqual(5, outcome.runs)
        self.assertEqual(3, outcome.completed_runs)
        self.assertEqual(1, outcome.confirmed_resolved)
        self.assertEqual(2, outcome.open)
        # Three completed runs, three ticket records: none is unobservable.
        self.assertEqual(0, outcome.unknown)

    def test_completed_runs_without_tickets_are_unknown(self) -> None:
        outcome = business_outcome(["completed", "completed"], [])
        self.assertEqual(2, outcome.unknown)
        self.assertEqual(0, outcome.confirmed_resolved)


class WindowTest(unittest.IsolatedAsyncioTestCase):
    def test_bounds_are_half_open_and_naive(self) -> None:
        lower, upper = _window_bounds(date(2026, 9, 1), date(2026, 9, 22))
        self.assertEqual("2026-09-01 00:00:00", str(lower))
        self.assertEqual("2026-09-23 00:00:00", str(upper))
        self.assertIsNone(lower.tzinfo)
        self.assertEqual((None, None), _window_bounds(None, None))

    async def test_window_filters_every_population_and_is_echoed(self) -> None:
        statements: list[str] = []

        class Rows:
            def all(self):
                return []

        class Session:
            async def execute(self, statement):
                statements.append(str(statement))
                return Rows()

            async def scalars(self, statement):
                statements.append(str(statement))
                return []

            async def scalar(self, statement):
                statements.append(str(statement))
                return 0

        result = await experience_metrics(
            uuid.uuid4(),
            date_from=date(2026, 9, 1),
            date_to=date(2026, 9, 22),
            user=SimpleNamespace(id=uuid.uuid4(), role="admin", is_demo=False),
            db=Session(),
        )
        self.assertEqual(date(2026, 9, 1), result.window.date_from)
        self.assertEqual(date(2026, 9, 22), result.window.date_to)
        answers_sql, feedback_sql, cases_sql, runs_sql, tickets_sql = statements[:5]
        for sql in (answers_sql, feedback_sql, cases_sql):
            self.assertIn("messages.created_at >=", sql)
            self.assertIn("messages.created_at <", sql)
        self.assertIn("agent_runs.created_at >=", runs_sql)
        self.assertIn("service_tickets.created_at >=", tickets_sql)
        self.assertIn("knowledge_bases.workspace_id", tickets_sql)
        # An empty population is "no data", never 0%; the flat fields
        # deprecated in batch D are gone.
        self.assertIsNone(result.verified_answer_rate.rate)
        self.assertNotIn("reliable_answer_rate", result.model_dump())
        self.assertEqual(0, result.resolution.answers)

    async def test_inverted_window_is_rejected(self) -> None:
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as raised:
            await experience_metrics(
                uuid.uuid4(),
                date_from=date(2026, 9, 22),
                date_to=date(2026, 9, 1),
                user=SimpleNamespace(id=uuid.uuid4(), role="admin", is_demo=False),
                db=None,
            )
        self.assertEqual("invalid_window", raised.exception.detail["code"])
