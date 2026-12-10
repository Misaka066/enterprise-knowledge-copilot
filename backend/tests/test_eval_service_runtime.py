import asyncio
import unittest
import math
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.eval import experience_metrics, run_eval_endpoint
from app.models.eval import EvalQuestion, EvalRun
from app.observability.budget import ModelBudgetExceededError
from app.rag.generator import FALLBACK_NO_CONTEXT
from app.rag.execution import RagCompleted, RagDelta
from app.rag.prompt import build_chat_messages
from app.rag.verifier import VerificationResult
from app.retrieval.applicability import business_today
from app.retrieval.vector_search import Candidate
from app.schemas.eval import EvalRunRequest
from app.services.eval_service import (
    EvalMetricIncompleteError,
    EvalScoringError,
    _evidence_coverage,
    _legacy_metrics,
    run_eval,
)

try:
    import jieba  # noqa: F401

    _HAS_JIEBA = True
except ImportError:
    _HAS_JIEBA = False


def _candidate(chunk_id: uuid.UUID) -> Candidate:
    return Candidate(
        chunk_id=chunk_id,
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=0,
        content="行程结束后 7 天内提交报销申请。",
        heading_path="差旅制度",
        page_from=1,
        page_to=1,
        score=0.9,
    )


async def _successful_assessment(*args, refusal=False, **kwargs):
    """Fixture verdicts; the runtime must preserve the two independent fields."""
    return {"correctness": True, "semantic_refusal": refusal}


class FakeEvalRagEngine:
    def __init__(self, candidates_by_case: list[list[Candidate]]) -> None:
        self.candidates_by_case = list(candidates_by_case)

    async def stream(self, request):
        candidates = self.candidates_by_case.pop(0)
        answer = (
            FALLBACK_NO_CONTEXT
            if "VPN" in request.question
            else f"{candidates[0].content.rstrip('。.!！')} [1]。"
        )
        verification = VerificationResult(
            answer=answer,
            supported="VPN" not in request.question,
            status="supported" if "VPN" not in request.question else "unsupported",
            confidence=1.0 if "VPN" not in request.question else 0.0,
            citations=candidates if "VPN" not in request.question else [],
            reason="supported" if "VPN" not in request.question else "no_context",
            coverage="complete" if "VPN" not in request.question else "not_answered",
        )
        yield RagDelta(answer)
        yield RagCompleted(
            answer=verification.answer,
            candidates=candidates,
            verification=verification,
            messages=build_chat_messages(request.question, candidates),
            trace_id=str(uuid.uuid4()),
            route="simple",
            tool_calls=[],
            execution={"path": "direct", "corrections": 0, "cost": 0.0},
        )


class EvalSession:
    def __init__(self, questions: list[EvalQuestion]):
        self.questions = questions
        self.added: list[EvalRun] = []
        self.commits = 0
        self.refreshed = []

    async def scalars(self, statement):
        return self.questions

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1

    async def refresh(self, item):
        self.refreshed.append(item)


class EvalRuntimeSettingsTest(unittest.IsolatedAsyncioTestCase):
    def test_historical_metric_priority_preserves_zero_and_explicit_unknown(self):
        run = SimpleNamespace(
            metrics={"answer_correctness": 0.0, "p95_latency_ms": None},
            detail={"aggregate": {"answer_correctness": 1.0, "p95_latency_ms": 40,
                                  "faithfulness": 0.0, "citation_accuracy": None}},
            answer_correctness=0.5, p95_latency_ms=80, faithfulness=1.0,
            citation_accuracy=1.0, recall_at_k=0.75,
        )
        metrics = _legacy_metrics(run)
        self.assertEqual(0.0, metrics["answer_correctness"])
        self.assertIsNone(metrics["p95_latency_ms"])
        self.assertEqual(0.0, metrics["faithfulness"])
        self.assertIsNone(metrics["citation_accuracy"])
        self.assertEqual(0.75, metrics["recall_at_k"])
        self.assertEqual({"answer_correctness": 0.0, "p95_latency_ms": None}, run.metrics)

    async def test_explicit_and_none_baselines_never_query_historical_runs(self):
        chunk_id, kb_id = uuid.uuid4(), uuid.uuid4()
        question = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=kb_id,
                                question="报销多久提交?", expected_chunk_ids=[str(chunk_id)])
        runtime = {"vector_top_k": 10, "keyword_top_k": 10, "rrf_k": 60,
                   "rerank_top_k": 5, "llm_provider": "dev", "llm_model": "dev-llm"}
        for selection in ("explicit", "none"):
            with self.subTest(selection=selection):
                previous = AsyncMock(side_effect=AssertionError("must not query local baseline"))
                with (
                    patch("app.services.eval_service._previous_run", new=previous),
                    patch("app.services.eval_service.retrieve", new=AsyncMock(return_value=[_candidate(chunk_id)])),
                ):
                    run = await run_eval(
                        EvalSession([question]), kb_id, runtime_settings_override=runtime,
                        baseline_selection=selection,
                        baseline_metrics={"recall_at_k": 0.0} if selection == "explicit" else None,
                        baseline_provenance={"source": "fixture-baseline.json", "sha256": "fixture-digest"},
                    )
                previous.assert_not_awaited()
                self.assertIsNone(run.baseline_run_id)
                self.assertEqual({"selection": selection, "local_run_id": None,
                                  "source": "fixture-baseline.json", "sha256": "fixture-digest"},
                                 run.detail["provenance"]["baseline"])

    async def test_experience_metrics_only_query_chat_messages(self) -> None:
        statements = []

        class Rows:
            def all(self):
                return []

        class MetricsSession:
            async def execute(self, statement):
                statements.append(statement)
                return Rows()

            async def scalars(self, statement):
                statements.append(statement)
                return []

            async def scalar(self, statement):
                statements.append(statement)
                return 0

        await experience_metrics(
            uuid.uuid4(),
            user=SimpleNamespace(id=uuid.uuid4(), role="admin", is_demo=False),
            db=MetricsSession(),
        )

        assistant_sql = str(statements[0])
        feedback_sql = str(statements[1])
        case_sql = str(statements[2])
        self.assertIn("messages.message_kind", assistant_sql)
        self.assertIn("messages.message_kind", feedback_sql)
        self.assertIn("messages.message_kind", case_sql)
        # O-01/O-03: ratings and issue reports are fetched with their kind and
        # bucketed separately in answer_metrics, so refusals never enter the
        # helpfulness denominator; intake cases join on the same answer window.
        self.assertIn("feedbacks.kind", feedback_sql)
        self.assertIn("feedback_cases.status", case_sql)
        for sql in (assistant_sql, feedback_sql, case_sql):
            self.assertIn("conversations.demo_session_id IS NULL", sql)

    async def test_generation_eval_returns_429_when_daily_budget_is_exhausted(self) -> None:
        from types import SimpleNamespace

        budget_error = ModelBudgetExceededError(
            budget_date=date(2026, 7, 10),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.01"),
        )
        with (
            patch("app.api.v1.eval.require_kb_ai_consume", new=AsyncMock()),
            patch("app.api.v1.eval.preflight_user_budget", new=AsyncMock()),
            patch(
                "app.api.v1.eval.resolve_workspace_runtime_settings",
                new=AsyncMock(return_value=({}, {"state": "primary"})),
            ),
            patch(
                "app.api.v1.eval.get_effective_settings",
                new=AsyncMock(return_value={}),
            ),
            patch("app.api.v1.eval.run_eval", new=AsyncMock(side_effect=budget_error)),
        ):
            db = SimpleNamespace(
                get=AsyncMock(return_value=SimpleNamespace(workspace_id=uuid.uuid4()))
            )
            with self.assertRaises(HTTPException) as raised:
                await run_eval_endpoint(
                    uuid.uuid4(),
                    EvalRunRequest(top_k=8, run_generation=True),
                    user=SimpleNamespace(id=uuid.uuid4()),
                    db=db,
                )

        self.assertEqual(429, raised.exception.status_code)
        self.assertEqual("model_budget_exhausted", raised.exception.detail["code"])

    async def test_run_endpoint_forwards_a_pinned_business_date(self) -> None:
        from types import SimpleNamespace

        run = AsyncMock(return_value="run")
        with (
            patch("app.api.v1.eval.require_kb_ai_consume", new=AsyncMock()),
            patch("app.api.v1.eval.preflight_user_budget", new=AsyncMock()),
            patch(
                "app.api.v1.eval.resolve_workspace_runtime_settings",
                new=AsyncMock(return_value=({}, {"state": "primary"})),
            ),
            patch("app.api.v1.eval.get_effective_settings", new=AsyncMock(return_value={})),
            patch("app.api.v1.eval.run_eval", new=run),
        ):
            db = SimpleNamespace(
                get=AsyncMock(return_value=SimpleNamespace(workspace_id=uuid.uuid4()))
            )
            await run_eval_endpoint(
                uuid.uuid4(),
                EvalRunRequest.model_validate({"business_date": "2026-09-01"}),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=db,
            )
        self.assertEqual(date(2026, 9, 1), run.await_args.kwargs["business_date"])

    async def test_run_eval_uses_runtime_retrieval_settings_and_unknown_cost(self) -> None:
        expected_chunk_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        question = EvalQuestion(
            id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            question="报销多久提交?",
            expected_chunk_ids=[str(expected_chunk_id)],
        )
        db = EvalSession([question])
        runtime_settings = {
            "vector_top_k": 11,
            "keyword_top_k": 12,
            "rrf_k": 70,
            "rerank_top_k": 5,
            "max_generation_context_chunks": 6,
            "rerank_provider": "none",
            "parser_profile": "fast",
            "vision_provider": "dev",
            "ocr_provider": "dev",
        }

        candidate = _candidate(expected_chunk_id)
        judged_on: list[date] = []

        async def retrieve_on_pinned_day(*args, **kwargs):
            judged_on.append(business_today())
            return [candidate]

        with (
            patch(
                "app.services.eval_service.get_effective_settings",
                new=AsyncMock(return_value=runtime_settings),
            ),
            patch(
                "app.services.eval_service.retrieve",
                new=AsyncMock(side_effect=retrieve_on_pinned_day),
            ) as retrieve,
        ):
            run = await run_eval(db, kb_id, business_date=date(2026, 6, 1))

        # I-07: applicability inside the run is judged on the pinned day,
        # which is recorded so a later run can reuse it.
        self.assertEqual([date(2026, 6, 1)], judged_on)
        self.assertNotEqual(date(2026, 6, 1), business_today())

        retrieve.assert_awaited_once_with(
            db,
            "报销多久提交?",
            [kb_id],
            top_k=5,
            runtime_settings=runtime_settings,
        )
        self.assertEqual(
            {
                "top_k": 5,
                "max_generation_context_chunks": 6,
                "vector_top_k": 11,
                "keyword_top_k": 12,
                "rrf_k": 70,
                "rerank_provider": "none",
                "parser_profile": "fast",
                "vision_provider": "dev",
                "ocr_provider": "dev",
                "business_date": "2026-06-01",
                "business_date_pinned": True,
                # A session double serves no recorded knowledge snapshot.
                "served_versions": None,
                "served_versions_sha256": None,
                "preview": False,
                "preview_version_ids": [],
            },
            run.config,
        )
        self.assertIsNone(run.total_cost)
        question_detail = run.detail["questions"][0]
        self.assertEqual("text", question_detail["question_type"])
        self.assertEqual("hit", question_detail["failure_reason"])
        self.assertEqual([str(expected_chunk_id)], question_detail["citation_hit_chunk_ids"])
        self.assertEqual(
            [
                {
                    "chunk_id": str(expected_chunk_id),
                    "document_id": str(candidate.document_id),
                    "score": 0.9,
                    "heading_path": "差旅制度",
                    "page_from": 1,
                    "page_to": 1,
                    "neighbor_of": None,
                }
            ],
            question_detail["candidates"],
        )
        # retrieval-only:citation_accuracy 不再假填为 recall,而是 None(无生成可评)。
        self.assertIsNone(run.citation_accuracy)
        self.assertIsNone(run.faithfulness)

    async def test_baseline_run_is_judged_on_the_same_business_date(self) -> None:
        """Review P3: a pinned run compares only with runs pinned to the same
        day; an unpinned run never picks a pinned one as its baseline."""

        from sqlalchemy.dialects import postgresql
        from sqlalchemy.ext.asyncio import AsyncSession

        from app.services.eval_service import _previous_run

        class _Capture(AsyncSession):
            def __init__(self) -> None:  # no engine needed to capture the query
                self.statements: list[str] = []

            async def scalar(self, statement):
                self.statements.append(
                    str(
                        statement.compile(
                            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                        )
                    )
                )
                return None

        db = _Capture()
        identity = {"kb_id": uuid.uuid4(), "suite_name": "kb-live", "dataset_hash": "h"}
        await _previous_run(db, **identity, pinned_business_date=date(2026, 6, 1))
        await _previous_run(db, **identity)
        pinned_sql, unpinned_sql = db.statements
        self.assertIn("AS BOOLEAN) IS true", pinned_sql)
        self.assertIn("= '2026-06-01'", pinned_sql)
        self.assertIn("AS BOOLEAN) IS NOT true", unpinned_sql)
        self.assertNotIn("2026-06-01", unpinned_sql)

    async def test_neighbours_do_not_count_as_retrieval_hits(self) -> None:
        # A same-section neighbour of a hit is context, not a hit: expecting
        # the neighbour's chunk must still be a miss, and the neighbour must
        # not inflate recall or the ideal ranking.
        seed = _candidate(uuid.uuid4())
        neighbour = Candidate(**{**seed.__dict__, "chunk_id": uuid.uuid4(), "seq": 1,
                                 "neighbor_of": seed.chunk_id})
        kb_id = uuid.uuid4()
        question = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=kb_id,
                                question="报销多久提交?", expected_chunk_ids=[str(neighbour.chunk_id)])
        db = EvalSession([question])
        runtime_settings = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60, "rerank_top_k": 8,
                            "neighbor_expansion_chunks": 2}
        with (
            patch("app.services.eval_service.get_effective_settings",
                  new=AsyncMock(return_value=runtime_settings)),
            patch("app.services.eval_service.retrieve", new=AsyncMock(return_value=[seed, neighbour])),
        ):
            run = await run_eval(db, kb_id)

        detail = run.detail["questions"][0]
        self.assertEqual("miss", detail["failure_reason"])
        self.assertEqual([str(seed.chunk_id)], detail["retrieved_chunk_ids"])
        self.assertEqual(0.0, run.recall_at_k)
        self.assertEqual([None, str(seed.chunk_id)], [item["neighbor_of"] for item in detail["candidates"]])

    async def test_generation_scoring_reads_renumbered_citations_from_verification(self) -> None:
        # The engine renumbers delivered citations by appearance, so `[1]` in
        # the answer is verification.citations[0], not the first packed chunk.
        packed = [_candidate(uuid.uuid4()) for _ in range(3)]
        cited = packed[2]
        question = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(),
                                question="报销多久提交?", expected_chunk_ids=[str(cited.chunk_id)])
        runtime = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60, "rerank_top_k": 8,
                   "llm_provider": "dev", "llm_model": "dev-llm"}

        class RenumberingEngine:
            async def stream(self, request):
                answer = f"{cited.content.rstrip('。')} [1]。"
                verification = VerificationResult(
                    answer=answer, supported=True, status="supported", confidence=1.0,
                    citations=[cited], reason="supported", coverage="complete",
                )
                yield RagCompleted(
                    answer=answer, candidates=packed, verification=verification,
                    messages=build_chat_messages(request.question, packed),
                    trace_id=str(uuid.uuid4()), route="simple", tool_calls=[],
                    execution={"path": "direct", "corrections": 0, "cost": 0.0},
                )

        with (
            patch("app.services.eval_service.get_effective_settings", new=AsyncMock(return_value=runtime)),
            patch("app.services.eval_service.faithfulness", new=AsyncMock(return_value=1)),
            patch("app.services.eval_service.answer_relevancy", new=AsyncMock(return_value=1)),
            patch("app.services.eval_service.context_precision", new=AsyncMock(return_value=1)) as precision,
            patch("app.services.eval_service.citation_accuracy", new=AsyncMock(return_value=1)) as expected_accuracy,
            patch("app.services.eval_service.citation_support_accuracy", new=AsyncMock(return_value=1)) as support,
            patch("app.services.eval_service.answer_assessment", new=AsyncMock(side_effect=_successful_assessment)),
        ):
            run = await run_eval(EvalSession([question]), question.knowledge_base_id,
                                 run_generation=True, rag_engine=RenumberingEngine())

        self.assertEqual([str(cited.chunk_id)], run.detail["questions"][0]["cited_chunk_ids"])
        self.assertEqual([cited], expected_accuracy.await_args.args[1])
        self.assertEqual([cited], support.await_args.args[1])
        # Context-level scorers still see the complete packed context.
        self.assertEqual(packed, precision.await_args.args[1])

    async def test_generation_context_limit_is_shared_by_engine_judge_and_report(self) -> None:
        for configured, expected_limit in ((None, 6), (4, 4)):
            with self.subTest(configured=configured):
                candidates = [_candidate(uuid.uuid4()) for _ in range(8)]
                question = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(),
                                        question="报销多久提交?", expected_chunk_ids=[str(candidates[0].chunk_id)])
                runtime = {"vector_top_k": 30, "keyword_top_k": 30, "rrf_k": 60,
                           "rerank_top_k": 8, "llm_provider": "dev", "llm_model": "dev-llm"}
                if configured is not None:
                    runtime["max_generation_context_chunks"] = configured
                observed = []

                class LimitedContextEngine:
                    async def stream(self, request):
                        observed.append(request.runtime_settings)
                        selected = candidates[:request.runtime_settings["max_generation_context_chunks"]]
                        async for event in FakeEvalRagEngine([selected]).stream(request):
                            yield event

                with (
                    patch("app.services.eval_service.settings.max_generation_context_chunks", 6),
                    patch("app.services.eval_service.get_effective_settings", new=AsyncMock(return_value=runtime)),
                    patch("app.services.eval_service.faithfulness", new=AsyncMock(return_value=1)),
                    patch("app.services.eval_service.answer_relevancy", new=AsyncMock(return_value=1)),
                    patch("app.services.eval_service.context_precision", new=AsyncMock(return_value=1)) as precision,
                    patch("app.services.eval_service.citation_accuracy", new=AsyncMock(return_value=1)),
                    patch("app.services.eval_service.citation_support_accuracy", new=AsyncMock(return_value=1)),
                    patch("app.services.eval_service.answer_assessment", new=AsyncMock(side_effect=_successful_assessment)),
                ):
                    run = await run_eval(EvalSession([question]), question.knowledge_base_id,
                                         run_generation=True, rag_engine=LimitedContextEngine())
                self.assertEqual(8, observed[0]["rerank_top_k"])
                self.assertEqual(expected_limit, observed[0]["max_generation_context_chunks"])
                self.assertEqual(expected_limit, len(precision.await_args.args[1]))
                self.assertEqual(expected_limit, precision.await_args.args[3]["max_generation_context_chunks"])
                self.assertEqual(expected_limit, run.config["max_generation_context_chunks"])
                self.assertEqual(expected_limit, run.detail["provenance"]["runtime"]["max_generation_context_chunks"])
                self.assertEqual(expected_limit, run.detail["questions"][0]["generation_context_count"])

    async def test_equivalent_anchor_scoring_and_default_flat_compatibility(self) -> None:
        a, b, c, miss = [str(uuid.uuid4()) for _ in range(4)]
        cases = (
            (None, [b], 0, 0),
            ([[a, b]], [b], 1, None),
            ([[a, b], [c]], [b, a], .5, None),
            ([[a], [a]], [a, a], 1, 1),
            ([[a], [c]], [miss, a, c], 1,
             (1 / math.log2(3) + .5) / (1 + 1 / math.log2(3))),
        )
        for groups, retrieved, expected_recall, expected_ndcg in cases:
            with self.subTest(groups=groups, retrieved=retrieved):
                question = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), case_id="fixture",
                                        question="fixture", expected_chunk_ids=[a])
                runtime = {"vector_top_k": 8, "keyword_top_k": 8, "rrf_k": 60, "rerank_top_k": 8}
                with (
                    patch("app.services.eval_service.get_effective_settings", new=AsyncMock(return_value=runtime)),
                    patch("app.services.eval_service.retrieve", new=AsyncMock(
                        return_value=[_candidate(uuid.UUID(item)) for item in retrieved])),
                ):
                    run = await run_eval(EvalSession([question]), question.knowledge_base_id,
                                         expected_evidence_groups={"fixture": groups} if groups is not None else None)
                self.assertEqual(expected_recall, run.metrics["recall_at_k"])
                if expected_ndcg is None:
                    self.assertIsNone(run.metrics["ndcg_at_k"])
                else:
                    self.assertAlmostEqual(expected_ndcg, run.metrics["ndcg_at_k"])
                if groups is None:
                    self.assertNotIn("evidence_discounted_coverage_at_k", run.metrics)
                else:
                    value = run.metrics["evidence_discounted_coverage_at_k"]
                    self.assertLessEqual(value, 1)
                    self.assertGreaterEqual(value, 0)
                    self.assertEqual(set().union(*map(set, groups)),
                                     set(run.detail["questions"][0]["expected_chunk_ids"]))

    def test_equivalent_chunks_do_not_double_count_discounted_coverage(self) -> None:
        groups = [{"a", "b"}, {"c"}]
        self.assertEqual(_evidence_coverage(["a"], groups)["evidence_discounted_coverage_at_k"],
                         _evidence_coverage(["a", "b", "a"], groups)["evidence_discounted_coverage_at_k"])
        self.assertEqual(1, _evidence_coverage(["a"], [{"a", "b"}, {"a", "c"}])["evidence_discounted_coverage_at_k"])

    async def test_run_eval_closes_read_transaction_before_retrieval(self) -> None:
        kb_id = uuid.uuid4()
        question = EvalQuestion(
            id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            question="报销多久提交?",
            expected_chunk_ids=[],
        )
        db = AsyncMock(spec=AsyncSession)
        db.scalars.return_value = [question]
        db.in_transaction.return_value = True
        events: list[str] = []

        async def commit() -> None:
            events.append("commit")
            db.in_transaction.return_value = False

        async def retrieve(*args, **kwargs):
            events.append("retrieve")
            return []

        db.commit.side_effect = commit
        runtime_settings = {
            "vector_top_k": 11,
            "keyword_top_k": 12,
            "rrf_k": 70,
            "rerank_top_k": 5,
            "rerank_provider": "none",
        }
        with (
            patch(
                "app.services.eval_service.get_effective_settings",
                new=AsyncMock(return_value=runtime_settings),
            ),
            patch("app.services.eval_service.retrieve", new=retrieve),
            # The served-version snapshot is a read inside that transaction.
            patch(
                "app.services.eval_service._load_served_snapshot",
                new=AsyncMock(return_value=None),
            ),
        ):
            await run_eval(db, kb_id)

        self.assertEqual(["commit", "retrieve", "commit"], events)

    @unittest.skipUnless(_HAS_JIEBA, "jieba 未安装")
    async def test_run_generation_populates_generation_metrics(self) -> None:
        from app.rag.eval_metrics import faithfulness

        expected_chunk_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        question = EvalQuestion(
            id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            question="报销多久提交?",
            expected_chunk_ids=[str(expected_chunk_id)],
        )
        db = EvalSession([question])
        runtime_settings = {
            "vector_top_k": 11,
            "keyword_top_k": 12,
            "rrf_k": 70,
            "rerank_top_k": 5,
            "rerank_provider": "none",
            "max_generation_context_chunks": 6,
            "llm_provider": "dev",
            "llm_model": "dev-llm",
        }
        candidate = _candidate(expected_chunk_id)

        with (
            patch(
                "app.services.eval_service.get_effective_settings",
                new=AsyncMock(return_value=runtime_settings),
            ),
            patch(
                "app.services.eval_service.RagExecutionEngine",
                return_value=FakeEvalRagEngine([[candidate]]),
            ),
            patch("app.services.eval_service.faithfulness", new=AsyncMock(wraps=faithfulness)) as faithful,
        ):
            run = await run_eval(db, kb_id, run_generation=True)

        # DevLLM 答案取自上下文,断言被支持 → faithfulness 落值;引用对齐期望 chunk。
        self.assertIsNotNone(run.faithfulness)
        self.assertGreaterEqual(run.faithfulness, 0.5)
        self.assertIsNotNone(run.citation_accuracy)
        self.assertIsNotNone(run.total_cost)  # dev 成本为 0.0,但"已计算"而非 None
        self.assertTrue(run.detail["run_generation"])
        self.assertIn("answer_relevancy", run.detail["aggregate"])
        self.assertIn("generated_answer", run.detail["questions"][0])
        detail = run.detail["questions"][0]
        self.assertEqual("gold_chunk_match", detail["context_precision_mode"])
        self.assertGreater(detail["faithfulness_diagnostics"]["factual_claims"], 0)
        self.assertEqual(run.faithfulness, run.metrics["faithfulness_factual"])
        observations = run.detail["scoring_coverage"]["observations"]
        self.assertEqual(1, observations["planned_cases"])
        self.assertEqual(1, observations["metrics"]["faithfulness"]["scored"])
        self.assertEqual(1, observations["metrics"]["faithfulness_factual"]["scored"])
        self.assertEqual(question.question, faithful.await_args.kwargs["question"])
        # Candidate/protected baseline metrics accept finite numbers only;
        # version strings belong in the manifest and observations.
        self.assertNotIn("metric_contract_version", run.metrics)

    @unittest.skipUnless(_HAS_JIEBA, "jieba 未安装")
    async def test_generation_eval_measures_refusal_precision_and_recall(self) -> None:
        expected_chunk_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        answerable = EvalQuestion(
            id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            case_id="answerable",
            question="报销多久提交？",
            question_type="business",
            expected_chunk_ids=[str(expected_chunk_id)],
            evidence_anchors=["行程结束后 7 天内提交报销申请"],
            expected_answer="行程结束后 7 天内提交报销申请。",
        )
        refusal = EvalQuestion(
            id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            case_id="refusal",
            question="VPN 可以报销吗？",
            question_type="refusal",
            expected_chunk_ids=[],
            expected_answer=FALLBACK_NO_CONTEXT,
        )
        db = EvalSession([answerable, refusal])
        runtime_settings = {
            "vector_top_k": 11,
            "keyword_top_k": 12,
            "rrf_k": 70,
            "rerank_top_k": 5,
            "rerank_provider": "none",
            "max_generation_context_chunks": 6,
            "llm_provider": "dev",
            "llm_model": "dev-llm",
        }
        candidate = _candidate(expected_chunk_id)

        with (
            patch(
                "app.services.eval_service.get_effective_settings",
                new=AsyncMock(return_value=runtime_settings),
            ),
            patch(
                "app.services.eval_service.RagExecutionEngine",
                return_value=FakeEvalRagEngine([[candidate], [candidate]]),
            ),
        ):
            run = await run_eval(db, kb_id, run_generation=True)

        self.assertEqual(1.0, run.metrics["refusal_precision"])
        self.assertEqual(1.0, run.metrics["refusal_recall"])
        details = run.detail["questions"]
        self.assertFalse(details[0]["expected_refusal"])
        self.assertFalse(details[0]["predicted_refusal"])
        self.assertTrue(details[1]["expected_refusal"])
        self.assertTrue(details[1]["predicted_refusal"])

    @unittest.skipUnless(_HAS_JIEBA, "jieba 未安装")
    async def test_strict_generation_allows_correct_refusal_without_citations(self) -> None:
        expected_chunk_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        answerable = EvalQuestion(
            id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            case_id="strict-answerable",
            question="报销多久提交？",
            question_type="business",
            expected_chunk_ids=[str(expected_chunk_id)],
            evidence_anchors=["行程结束后 7 天内提交报销申请"],
            expected_answer="行程结束后 7 天内提交报销申请。",
        )
        refusal = EvalQuestion(
            id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            case_id="strict-refusal",
            question="VPN 可以报销吗？",
            question_type="refusal",
            expected_chunk_ids=[],
            expected_answer=FALLBACK_NO_CONTEXT,
        )
        db = EvalSession([answerable, refusal])
        runtime_settings = {
            "vector_top_k": 11,
            "keyword_top_k": 12,
            "rrf_k": 70,
            "rerank_top_k": 5,
            "rerank_provider": "none",
            "max_generation_context_chunks": 6,
            "llm_provider": "candidate",
            "llm_model": "candidate-model",
        }
        candidate = _candidate(expected_chunk_id)

        with (
            patch(
                "app.services.eval_service.get_effective_settings",
                new=AsyncMock(return_value=runtime_settings),
            ),
            patch(
                "app.services.eval_service.RagExecutionEngine",
                return_value=FakeEvalRagEngine([[candidate], [candidate]]),
            ),
            patch(
                "app.services.eval_service._judge_runtime",
                return_value={
                    **runtime_settings,
                    "llm_provider": "judge",
                    "llm_model": "judge-model",
                },
            ),
            patch("app.services.eval_service.resolve_runtime_pricing"),
            patch(
                "app.services.eval_service.faithfulness",
                new=AsyncMock(return_value=1.0),
            ),
            patch(
                "app.services.eval_service.answer_relevancy",
                new=AsyncMock(return_value=1.0),
            ),
            patch(
                "app.services.eval_service.context_precision",
                new=AsyncMock(return_value=1.0),
            ),
            patch(
                "app.services.eval_service.citation_accuracy",
                new=AsyncMock(return_value=1.0),
            ),
            patch(
                "app.services.eval_service.citation_support_accuracy",
                new=AsyncMock(side_effect=[1.0, None]),
            ),
            patch(
                "app.services.eval_service.answer_assessment",
                new=AsyncMock(side_effect=_successful_assessment),
            ),
            patch("app.services.eval_service.settings.eval_max_cost_usd", 1.0),
        ):
            run = await run_eval(
                db,
                kb_id,
                run_generation=True,
                strict_judge=True,
                agent_metrics={
                    "tool_selection_accuracy": 1.0,
                    "approval_safety_rate": 1.0,
                },
            )

        self.assertEqual("passed", run.gate["status"])
        self.assertIsNone(run.detail["questions"][1]["citation_accuracy"])

    async def test_explicit_same_model_judge_keeps_strict_scores_but_cannot_pass_release_gate(self):
        from contextlib import ExitStack

        chunk_id, kb_id = uuid.uuid4(), uuid.uuid4()
        question = EvalQuestion(
            id=uuid.uuid4(), knowledge_base_id=kb_id, case_id="same-model-case",
            question="报销多久提交？", question_type="business",
            expected_chunk_ids=[str(chunk_id)], evidence_anchors=["7 天内提交"],
            expected_answer="7 天内提交。",
        )
        runtime = {"vector_top_k": 10, "keyword_top_k": 10, "rrf_k": 60,
                   "rerank_top_k": 5, "rerank_provider": "none",
                   "max_generation_context_chunks": 6,
                   "llm_provider": "candidate", "llm_model": "selected-model"}
        db = EvalSession([question])
        with (
            patch("app.services.eval_service.get_effective_settings", new=AsyncMock(return_value=runtime)),
            patch("app.services.eval_service._judge_runtime", return_value=runtime),
            patch("app.services.eval_service.resolve_runtime_pricing"),
            patch("app.services.eval_service.settings.eval_max_cost_usd", 1.0),
            patch("app.services.eval_service.RagExecutionEngine",
                  return_value=FakeEvalRagEngine([[_candidate(chunk_id)]])),
            ExitStack() as stack,
        ):
            for metric in ("faithfulness", "answer_relevancy", "context_precision",
                           "citation_accuracy", "citation_support_accuracy"):
                stack.enter_context(patch(f"app.services.eval_service.{metric}",
                                          new=AsyncMock(return_value=1.0)))
            stack.enter_context(patch("app.services.eval_service.answer_assessment",
                                      new=AsyncMock(side_effect=_successful_assessment)))
            with self.assertRaisesRegex(RuntimeError, "eval_judge_not_independent"):
                await run_eval(db, kb_id, run_generation=True, strict_judge=True)
            run = await run_eval(db, kb_id, run_generation=True, strict_judge=True,
                                 allow_same_model_judge=True)
        self.assertEqual("not_applicable", run.gate["status"])
        self.assertEqual("same_model_judging_is_not_independent_validation", run.gate["reason"])
        self.assertEqual(1.0, run.metrics["answer_correctness"])

    async def test_strict_generation_rejects_uncited_refusal_on_answerable_case(self) -> None:
        # 可回答 case 被应用 fail closed 成无引用拒答时，citation_accuracy 必然为空。
        # 严格门禁必须以 eval_metric_incomplete 失败，不得把这类交付记为通过，
        # 也不得用其它指标补齐缺失字段。
        expected_chunk_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        answerable = EvalQuestion(
            id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            case_id="strict-answerable-refused",
            question="VPN 无法连接时应如何处理？",
            question_type="business",
            expected_chunk_ids=[str(expected_chunk_id)],
            evidence_anchors=["先确认本地网络连通性和多因素认证状态"],
            expected_answer="先确认本地网络连通性和多因素认证状态。",
        )
        db = EvalSession([answerable])
        runtime_settings = {
            "vector_top_k": 11,
            "keyword_top_k": 12,
            "rrf_k": 70,
            "rerank_top_k": 5,
            "rerank_provider": "none",
            "max_generation_context_chunks": 6,
            "llm_provider": "candidate",
            "llm_model": "candidate-model",
        }
        candidate = _candidate(expected_chunk_id)

        with (
            patch(
                "app.services.eval_service.get_effective_settings",
                new=AsyncMock(return_value=runtime_settings),
            ),
            patch(
                "app.services.eval_service.RagExecutionEngine",
                return_value=FakeEvalRagEngine([[candidate]]),
            ),
            patch(
                "app.services.eval_service._judge_runtime",
                return_value={
                    **runtime_settings,
                    "llm_provider": "judge",
                    "llm_model": "judge-model",
                },
            ),
            patch("app.services.eval_service.resolve_runtime_pricing"),
            patch(
                "app.services.eval_service.faithfulness",
                new=AsyncMock(return_value=0.0),
            ),
            patch(
                "app.services.eval_service.answer_relevancy",
                new=AsyncMock(return_value=0.0),
            ),
            patch(
                "app.services.eval_service.context_precision",
                new=AsyncMock(return_value=0.2),
            ),
            patch(
                "app.services.eval_service.citation_accuracy",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "app.services.eval_service.citation_support_accuracy",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "app.services.eval_service.answer_assessment",
                new=AsyncMock(return_value={"correctness": False, "semantic_refusal": True}),
            ),
            patch("app.services.eval_service.settings.eval_max_cost_usd", 1.0),
        ):
            with self.assertRaises(RuntimeError) as caught:
                await run_eval(
                    db,
                    kb_id,
                    run_generation=True,
                    strict_judge=True,
                    agent_metrics={
                        "tool_selection_accuracy": 1.0,
                        "approval_safety_rate": 1.0,
                    },
                )

        self.assertEqual("eval_metric_incomplete", str(caught.exception))
        self.assertIsInstance(caught.exception, EvalMetricIncompleteError)
        self.assertTrue(caught.exception.quality_only)
        self.assertEqual(0.0, caught.exception.metrics["answer_correctness"])
        self.assertIsNone(caught.exception.details[0]["citation_accuracy"])
        self.assertEqual(
            {"citation_accuracy": "no_valid_citations"},
            caught.exception.details[0]["metric_unscored_reasons"],
        )
        self.assertEqual([], db.added)


class PartialScoringEvidenceTest(unittest.IsolatedAsyncioTestCase):
    def scoring_fixture(self, question_count: int = 1):
        kb_id = uuid.uuid4()
        candidates = [_candidate(uuid.uuid4()) for _ in range(question_count)]
        questions = [EvalQuestion(
            id=uuid.uuid4(), knowledge_base_id=kb_id, case_id=f"partial-{index}",
            question=f"合成测试问题 {index}？", question_type="business",
            expected_answer=candidate.content, evidence_anchors=[candidate.content],
            expected_chunk_ids=[str(candidate.chunk_id)],
        ) for index, candidate in enumerate(candidates)]
        db = EvalSession(questions)
        runtime = {"vector_top_k": 20, "keyword_top_k": 20, "rrf_k": 60,
                   "rerank_top_k": 6, "max_generation_context_chunks": 6,
                   "llm_provider": "candidate", "llm_model": "candidate-model"}
        self.enterContext(patch("app.services.eval_service._judge_runtime", return_value={
            **runtime, "llm_provider": "judge", "llm_model": "judge-model",
        }))
        self.enterContext(patch("app.services.eval_service.resolve_runtime_pricing"))
        for name in (
            "faithfulness", "answer_relevancy", "context_precision", "citation_accuracy",
            "citation_support_accuracy",
        ):
            self.enterContext(patch(f"app.services.eval_service.{name}", new=AsyncMock(return_value=1.0)))
        self.enterContext(patch("app.services.eval_service.answer_assessment",
                                new=AsyncMock(side_effect=_successful_assessment)))
        return db, kb_id, {
            "run_generation": True, "strict_judge": True, "runtime_settings_override": runtime,
            "rag_engine": FakeEvalRagEngine([[candidate] for candidate in candidates]),
        }

    async def test_unknown_semantic_refusal_nulls_whole_run_rates_and_reports_coverage(self):
        db, kb_id, kwargs = self.scoring_fixture(question_count=2)
        kwargs["strict_judge"] = False
        assessments = [{"correctness": True, "semantic_refusal": False},
                       {"correctness": None, "semantic_refusal": None}]
        with patch("app.services.eval_service.answer_assessment", new=AsyncMock(side_effect=assessments)):
            run = await run_eval(db, kb_id, **kwargs)
        self.assertIsNone(run.metrics["refusal_precision"])
        self.assertIsNone(run.metrics["refusal_recall"])
        self.assertEqual(1, run.metrics["semantic_refusal_scored"])
        self.assertEqual(0.5, run.metrics["semantic_refusal_coverage"])
        self.assertIs(run.detail["questions"][0]["predicted_refusal"], False)
        self.assertIsNone(run.detail["questions"][1]["predicted_refusal"])

    async def test_semantic_refusal_is_independent_of_correctness_and_expected_type(self):
        db, kb_id, kwargs = self.scoring_fixture(question_count=2)
        db.questions[0].question_type = "refusal"
        kwargs["strict_judge"] = False
        assessments = [{"correctness": False, "semantic_refusal": False},
                       {"correctness": False, "semantic_refusal": True}]
        with patch("app.services.eval_service.answer_assessment", new=AsyncMock(side_effect=assessments)):
            run = await run_eval(db, kb_id, **kwargs)
        self.assertEqual(0.0, run.metrics["answer_correctness"])
        self.assertEqual(0.0, run.metrics["refusal_precision"])
        self.assertEqual(0.0, run.metrics["refusal_recall"])
        self.assertEqual(2, run.metrics["semantic_refusal_scored"])
        self.assertEqual(1.0, run.metrics["semantic_refusal_coverage"])
        self.assertEqual([False, True], [row["predicted_refusal"] for row in run.detail["questions"]])

    async def test_latency_segments_survive_success_failure_and_cancellation(self):
        for outcome in ("success", "failure", "cancelled"):
            with self.subTest(outcome=outcome):
                db, kb_id, kwargs = self.scoring_fixture()
                engine = kwargs["rag_engine"]
                clock = SimpleNamespace(now=100.0)

                class TimedEngine:
                    async def stream(self, request):
                        async for event in engine.stream(request):
                            clock.now += 2 if isinstance(event, RagDelta) else 3
                            yield event

                async def faithful(*args, **kwargs):
                    clock.now += 7
                    return 1.0

                async def relevant(*args, **kwargs):
                    clock.now += 11
                    if outcome == "failure":
                        raise RuntimeError("eval_judge_invalid_response")
                    if outcome == "cancelled":
                        raise asyncio.CancelledError()
                    return 1.0

                kwargs["rag_engine"] = TimedEngine()
                with (
                    patch("app.services.eval_service.time", SimpleNamespace(perf_counter=lambda: clock.now)),
                    patch("app.services.eval_service.settings.eval_max_cost_usd", 1.0),
                    patch("app.services.eval_service.faithfulness", new=faithful),
                    patch("app.services.eval_service.answer_relevancy", new=relevant),
                ):
                    if outcome == "success":
                        run = await run_eval(db, kb_id, **kwargs)
                        detail = run.detail["questions"][0]
                        for name, expected in (("response_completion", 5000), ("scoring", 18000)):
                            self.assertEqual(1, run.metrics[f"{name}_latency_ms_count"])
                            for quantile in ("p50", "p95", "p99"):
                                self.assertEqual(expected, run.metrics[f"{quantile}_{name}_latency_ms"])
                        self.assertEqual(23000, run.metrics["p95_latency_ms"])
                    elif outcome == "failure":
                        with self.assertRaises(EvalScoringError) as caught:
                            await run_eval(db, kb_id, **kwargs)
                        detail = caught.exception.details[0]
                        self.assertEqual([], db.added)
                    else:
                        with self.assertRaises(asyncio.CancelledError) as caught:
                            await run_eval(db, kb_id, **kwargs)
                        detail = caught.exception.eval_partial_details[0]
                        self.assertEqual([], db.added)
                self.assertEqual(2000, detail["first_token_latency_ms"])
                self.assertEqual(5000, detail["response_completion_latency_ms"])
                self.assertEqual(18000, detail["scoring_latency_ms"])
                self.assertEqual(23000, detail["case_latency_ms"])

    async def test_judge_failure_keeps_retrieval_and_earlier_scores_without_saving_a_run(self) -> None:
        for message in ("eval_judge_invalid_response", "eval_judge_unavailable", "opaque provider payload"):
            with self.subTest(message=message):
                db, kb_id, kwargs = self.scoring_fixture()
                original = RuntimeError(message)
                with patch("app.services.eval_service.answer_relevancy", new=AsyncMock(side_effect=original)):
                    with self.assertRaises(EvalScoringError) as caught:
                        await run_eval(db, kb_id, **kwargs)

                error = caught.exception
                expected_code = message if message.startswith("eval_judge_") else "eval_scoring_failed"
                self.assertEqual(expected_code, error.code)
                self.assertEqual(expected_code, str(error))
                self.assertIs(original, error.__cause__)
                for name in ("recall_at_k", "hit_at_k", "ndcg_at_k", "mrr", "faithfulness"):
                    self.assertEqual(1.0, error.metrics[name])
                self.assertIsNone(error.metrics.get("answer_relevancy"))
                self.assertIsNone(error.metrics.get("answer_correctness"))
                self.assertEqual(1, len(error.details))
                detail = error.details[0]
                self.assertEqual(1.0, detail["faithfulness"])
                self.assertEqual("supported", detail["verification_reason"])
                self.assertTrue(detail["generated_answer"].endswith("[1]。"))
                self.assertEqual(expected_code, detail["metric_unscored_reasons"]["answer_relevancy"])
                self.assertEqual([], db.added)

    async def test_cancelled_judge_keeps_partial_scores_and_remains_cancelled(self) -> None:
        db, kb_id, kwargs = self.scoring_fixture()
        in_judge = asyncio.Event()

        async def blocked_judge(*args, **judge_kwargs):
            in_judge.set()
            await asyncio.Event().wait()

        with patch("app.services.eval_service.answer_relevancy", new=blocked_judge):
            task = asyncio.create_task(run_eval(db, kb_id, **kwargs))
            try:
                await asyncio.wait_for(in_judge.wait(), timeout=1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError) as caught:
                    await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        self.assertTrue(task.cancelled())
        error = caught.exception
        self.assertEqual(1.0, error.eval_partial_metrics["faithfulness"])
        self.assertEqual(1.0, error.eval_partial_metrics["recall_at_k"])
        self.assertIsNone(error.eval_partial_metrics.get("answer_relevancy"))
        self.assertEqual(1, len(error.eval_partial_details))
        self.assertEqual("eval_scoring_cancelled",
                         error.eval_partial_details[0]["metric_unscored_reasons"]["answer_relevancy"])
        self.assertEqual([], db.added)

    async def test_judge_budget_failure_preserves_typed_api_error_and_partial_scores(self) -> None:
        db, kb_id, kwargs = self.scoring_fixture()
        original = ModelBudgetExceededError(
            budget_date=date(2026, 9, 7), limit=Decimal("1"), spent=Decimal("0.9"),
            reserved=Decimal("0"), requested=Decimal("0.2"),
        )
        with patch("app.services.eval_service.answer_relevancy", new=AsyncMock(side_effect=original)):
            with self.assertRaises(ModelBudgetExceededError) as caught:
                await run_eval(db, kb_id, **kwargs)

        self.assertIs(original, caught.exception)
        self.assertEqual("model_budget_exhausted", caught.exception.code)
        self.assertEqual(1.0, caught.exception.eval_partial_metrics["faithfulness"])
        self.assertEqual("model_budget_exhausted",
                         caught.exception.eval_partial_details[0]["metric_unscored_reasons"]["answer_relevancy"])
        self.assertEqual([], db.added)

    async def test_multi_question_failure_keeps_per_question_values_without_a_full_run_mean(self) -> None:
        db, kb_id, kwargs = self.scoring_fixture(question_count=2)
        original = RuntimeError("eval_judge_invalid_response")
        checkpoint = AsyncMock()
        with (
            patch("app.services.eval_service.faithfulness", new=AsyncMock(side_effect=[1.0, 0.25])),
            patch("app.services.eval_service.answer_relevancy", new=AsyncMock(side_effect=[1.0, original])),
        ):
            with self.assertRaises(EvalScoringError) as caught:
                await run_eval(db, kb_id, **kwargs, on_case_completed=checkpoint)

        error = caught.exception
        self.assertEqual({}, error.metrics)
        self.assertEqual(2, len(error.details))
        self.assertEqual([str(question.id) for question in db.questions],
                         [detail["question_id"] for detail in error.details])
        self.assertEqual(1.0, error.details[0]["answer_correctness"])
        self.assertEqual(1.0, error.details[0]["faithfulness"])
        self.assertEqual(0.25, error.details[1]["faithfulness"])
        self.assertIsNone(error.details[1].get("answer_correctness"))
        self.assertEqual([], db.added)
        checkpoint.assert_awaited_once()
        self.assertEqual(str(db.questions[0].id), checkpoint.await_args.args[0]["question_id"])
        self.assertEqual(1.0, checkpoint.await_args.args[0]["answer_correctness"])


if __name__ == "__main__":
    unittest.main()
