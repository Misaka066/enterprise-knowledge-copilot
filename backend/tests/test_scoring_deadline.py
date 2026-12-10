"""Scoring budgets use real metric branches and fake time, without test traffic."""

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import httpx
import pytest

from app.evaluation.provider_pacing import EvaluationRequestPacer
from app.evaluation.scoring_deadline import (
    ScoringDeadlineExceeded,
    get_scoring_deadline,
    plan_judge_calls,
    use_scoring_deadline,
)
from app.models.eval import EvalQuestion
from app.providers.base import LLMResult
from app.providers import openai_compatible
from app.rag import eval_metrics
from app.rag.execution import RagCompleted, RagDelta
from app.rag.generator import align_citations
from app.rag.verifier import VerificationResult
from app.services import eval_service


URL = "https://fixture.invalid/v1/chat/completions"
EIGHT_CLAIM_ANSWER = "断言零成立 [1][2]。" + "".join(
    f"断言{index}成立 [1]。" for index in range(1, 8)
)


def install_judge(monkeypatch, *, before=None, correctness=True):
    """Exercise both actual parsers while replacing only the provider boundary."""
    async def generate(messages, **kwargs):
        if before is not None:
            await before(messages, **kwargs)
        joint = "semantic_refusal" in messages[0]["content"]
        return LLMResult(content=json.dumps(
            {"correctness": correctness, "semantic_refusal": False} if joint else {"verdict": True}
        ))

    generate_mock = AsyncMock(side_effect=generate)
    monkeypatch.setattr(eval_metrics, "get_llm", lambda *args, **kwargs: SimpleNamespace(generate=generate_mock))
    return generate_mock


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    async def sleep(self, delay):
        self.now += delay


def make_pacer(clock):
    return EvaluationRequestPacer(
        {URL: {"fixture-model"}}, interval_seconds=15, cooldown_seconds=60,
        clock=clock, sleep=clock.sleep,
    )


def candidate(index):
    return SimpleNamespace(
        chunk_id=uuid.UUID(int=index + 1), document_id=uuid.UUID(int=100),
        content=f"合成证据 {index}", heading_path="合成规则", page_from=1,
        page_to=1, score=1.0,
    )


async def fake_attempt(pacer, *, status=200):
    request = httpx.Request("POST", URL, json={
        "model": "fixture-model", "stream": False, "max_tokens": 256,
    })
    await pacer.before_request(request)
    await pacer.after_response(httpx.Response(status, request=request, json={
        "choices": [{"message": {"content": '{"verdict":true}'}, "finish_reason": "stop"}],
    }))


class FakeEngine:
    def __init__(self, answer, candidates, pacer):
        self.answer, self.candidates, self.pacer = answer, candidates, pacer

    async def stream(self, request):
        # Candidate generation and the batch verifier share the same pacer.
        for _ in range(2):
            await fake_attempt(self.pacer)
        yield RagDelta(self.answer)
        yield RagCompleted(
            answer=self.answer, candidates=self.candidates,
            verification=VerificationResult(
                answer=self.answer, supported=True, status="supported", confidence=1,
                citations=align_citations(self.answer, self.candidates), reason="supported",
                coverage="complete",
            ),
            messages=[{"role": "user", "content": request.question}],
            trace_id="fixture-trace", route="simple", tool_calls=[],
            execution={"path": "direct", "corrections": 0, "cost": 0.0},
            token_in=10, token_out=20,
        )


@pytest.fixture
def eval_fixture(monkeypatch):
    def make(answer, pacer):
        candidates = [candidate(0), candidate(1)]
        kb_id = uuid.UUID(int=101)
        question = EvalQuestion(
            id=uuid.UUID(int=102), knowledge_base_id=kb_id, suite_name="deadline-fixture",
            case_id="synthetic-037-shape", question="合成测试应如何执行？",
            question_type="business", expected_answer="按合成证据执行。",
            evidence_anchors=[candidates[0].content],
            expected_chunk_ids=[str(candidates[0].chunk_id)],
        )
        added = []
        db = SimpleNamespace(
            scalars=AsyncMock(return_value=[question]), add=added.append,
            commit=AsyncMock(), refresh=AsyncMock(), added=added,
        )
        runtime = {
            "rerank_top_k": 2, "max_generation_context_chunks": 2,
            "vector_top_k": 20, "keyword_top_k": 20, "rrf_k": 60,
            "llm_provider": "candidate", "llm_model": "fixture-candidate",
        }
        monkeypatch.setattr(eval_service, "_judge_runtime", lambda *args, **kwargs: {
            **runtime, "llm_provider": "judge", "llm_model": "fixture-judge",
        })
        monkeypatch.setattr(eval_service, "resolve_runtime_pricing", lambda *args: None)
        monkeypatch.setattr(eval_service.settings, "eval_max_cost_usd", 1.0)
        return db, kb_id, {
            "run_generation": True, "strict_judge": True, "suite_name": "deadline-fixture",
            "runtime_settings_override": runtime,
            "rag_engine": FakeEngine(answer, candidates, pacer),
        }
    return make


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,count,has_expected,expected_answer", [
    (EIGHT_CLAIM_ANSWER, 2, True, "标准答案"),
    ("同一断言 [1][1]。另一断言 [2]。", 3, False, None),
    ("A[1][1]。[99]。X[0][4]。", 3, False, "标准答案"),
    ("", 0, False, " "),
    ("有内容但没有引用。", 0, True, "标准答案"),
])
async def test_call_plan_matches_actual_metric_calls(
    monkeypatch, answer, count, has_expected, expected_answer,
):
    candidates = [candidate(index) for index in range(count)]
    cited = align_citations(answer, candidates)
    expected = {str(candidate(0).chunk_id)} if has_expected else None
    judge = install_judge(monkeypatch, correctness=True if (expected_answer or "").strip() else None)
    planned = plan_judge_calls(
        answer=answer, candidates=candidates, cited=cited,
        expected_ids=expected, expected_answer=expected_answer,
    )
    scores = {
        "faithfulness": partial(eval_metrics.faithfulness, answer, "证据"),
        "answer_relevancy": partial(eval_metrics.answer_relevancy, "问题", answer),
        "context_precision": partial(eval_metrics.context_precision, "问题", candidates, expected),
        "expected_chunk_citation_accuracy": partial(
            eval_metrics.citation_accuracy, "问题", cited, expected,
        ),
        "citation_accuracy": partial(eval_metrics.citation_support_accuracy, answer, candidates),
        "answer_correctness": partial(
            eval_metrics.answer_assessment, "问题", answer, expected_answer, "证据",
        ),
    }
    actual = {"citation_coverage": 0}
    for name, score in scores.items():
        before = judge.await_count
        await score(strict=True)
        actual[name] = judge.await_count - before
    assert planned == actual
    assert planned["answer_correctness"] == 1
    if answer == EIGHT_CLAIM_ANSWER:
        assert planned["faithfulness"] == 8
        assert planned["citation_accuracy"] == 9
        assert sum(planned.values()) == 19


@pytest.mark.asyncio
async def test_minimum_wait_includes_existing_debt_and_429_cooldown():
    clock = Clock()
    pacer = make_pacer(clock)
    pacer.next_at = clock() + 7
    assert pacer.minimum_wait_seconds(0) == 0
    assert pacer.minimum_wait_seconds(1) == 7
    assert pacer.minimum_wait_seconds(19) == 277
    await fake_attempt(pacer, status=429)
    assert pacer.minimum_wait_seconds(3) == 90  # 60s cooldown + two 15s intervals.
    clock.now += 65
    assert pacer.minimum_wait_seconds(3) == 30


def test_deadline_context_is_opt_in_and_restored_after_nested_failure():
    clock = Clock()
    pacer = make_pacer(clock)
    assert get_scoring_deadline() is None
    with use_scoring_deadline(
        case_deadline=1000, budget_day_deadline=2000, pacer=pacer, request_id="outer",
    ) as outer:
        with pytest.raises(ScoringDeadlineExceeded):
            with use_scoring_deadline(
                case_deadline=100, budget_day_deadline=2000, pacer=pacer, request_id="inner",
            ) as inner:
                inner.check_remaining_calls({"faithfulness": 1})
        assert get_scoring_deadline() is outer
    assert get_scoring_deadline() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case_seconds,day_seconds,source", [
    (300, 900, "case"), (900, 300, "budget_day"),
])
async def test_impossible_case_preserves_deterministic_scores_before_any_judge(
    monkeypatch, eval_fixture, case_seconds, day_seconds, source,
):
    clock = Clock()
    pacer = make_pacer(clock)
    db, kb_id, kwargs = eval_fixture(EIGHT_CLAIM_ANSWER, pacer)
    judge = install_judge(monkeypatch)
    diagnostics = {}
    with use_scoring_deadline(
        case_deadline=clock() + case_seconds, budget_day_deadline=clock() + day_seconds,
        pacer=pacer, request_id="synthetic-037", diagnostics=diagnostics,
    ):
        with pytest.raises(eval_service.EvalScoringError) as caught:
            await eval_service.run_eval(db, kb_id, **kwargs)
    error = caught.value
    assert error.code == "eval_scoring_budget_exhausted"
    assert isinstance(error.__cause__, ScoringDeadlineExceeded)
    assert diagnostics["deadline_source"] == source
    assert diagnostics["planned_no_retry_judge_calls"] == 19
    assert diagnostics["http_attempts_before_scoring"] == 2
    assert diagnostics["pacing_debt_seconds"] == 15
    assert diagnostics["minimum_pacing_wait_seconds"] == 285
    assert diagnostics["remaining_seconds"] == 285
    assert diagnostics["remaining_no_retry_model_calls"] == 19
    assert error.metrics["recall_at_k"] == 1.0
    assert error.metrics["context_precision"] == 0.5
    assert error.metrics["expected_chunk_citation_accuracy"] == 0.5
    assert error.metrics["citation_coverage"] == 1.0
    assert "faithfulness" not in error.metrics
    assert error.details[0]["generated_answer"] == EIGHT_CLAIM_ANSWER
    assert error.details[0]["scoring_budget"] == diagnostics
    assert error.details[0]["metric_unscored_reasons"]["faithfulness"] == error.code
    assert judge.await_count == 0 and len(pacer.records) == 2
    assert db.added == []


@pytest.mark.asyncio
async def test_900_second_case_completes_21_attempts_and_uses_actual_prompt_manifest(
    monkeypatch, eval_fixture,
):
    clock = Clock()
    pacer = make_pacer(clock)
    db, kb_id, kwargs = eval_fixture(EIGHT_CLAIM_ANSWER, pacer)
    prompt = {"prompt_id": "rag_answer", "semantic_version": "rag-answer-v4",
              "canonical_sha256": "a" * 64}
    kwargs["rag_engine"].answer_prompt_manifest = prompt

    async def judge(*args, **kwargs):
        await fake_attempt(pacer)
        return True

    install_judge(monkeypatch, before=judge)
    diagnostics = {}
    with use_scoring_deadline(
        case_deadline=clock() + 900, budget_day_deadline=clock() + 1800,
        pacer=pacer, request_id="synthetic-037", diagnostics=diagnostics,
    ):
        run = await eval_service.run_eval(db, kb_id, **kwargs)
    assert run.status == "completed" and db.added == [run]
    assert len(pacer.records) == 21 and clock() == 400
    assert run.metrics["faithfulness"] == run.metrics["citation_accuracy"] == 1.0
    assert diagnostics["checks"][0]["minimum_pacing_wait_seconds"] == 285
    assert diagnostics["remaining_no_retry_model_calls"] == 0
    assert diagnostics["phase"] == "scoring_completed"
    assert next(row for row in run.prompt_manifest if row["prompt_id"] == "rag_answer") == prompt
    assert next(row for row in run.prompt_manifest if row["prompt_id"] == "eval_judge")[
        "semantic_version"
    ] == eval_metrics.EVAL_JUDGE_PROMPT_VERSION


@pytest.mark.asyncio
async def test_later_budget_failure_preserves_a_completed_model_metric(monkeypatch, eval_fixture):
    clock = Clock()
    pacer = make_pacer(clock)
    db, kb_id, kwargs = eval_fixture("合成断言成立 [1]。", pacer)

    async def slow_first_judge(*args, **kwargs):
        await fake_attempt(pacer)
        clock.now += 20
        return True

    judge = AsyncMock(side_effect=slow_first_judge)
    install_judge(monkeypatch, before=judge)
    with use_scoring_deadline(
        case_deadline=clock() + 80, budget_day_deadline=clock() + 900,
        pacer=pacer, request_id="partial-budget",
    ):
        with pytest.raises(eval_service.EvalScoringError) as caught:
            await eval_service.run_eval(db, kb_id, **kwargs)
    assert caught.value.code == "eval_scoring_budget_exhausted"
    assert caught.value.metrics["faithfulness"] == 1.0
    assert caught.value.metrics["context_precision"] == 0.5
    assert "answer_relevancy" not in caught.value.metrics
    assert judge.await_count == 1
    assert caught.value.details[0]["scoring_budget"]["remaining_no_retry_model_calls"] == 3


@pytest.mark.asyncio
async def test_no_citations_stays_a_quality_failure_with_sufficient_budget(monkeypatch, eval_fixture):
    clock = Clock()
    pacer = make_pacer(clock)
    db, kb_id, kwargs = eval_fixture("合成答案有内容但没有引用。", pacer)
    install_judge(monkeypatch)
    with use_scoring_deadline(
        case_deadline=clock() + 900, budget_day_deadline=clock() + 1800,
        pacer=pacer, request_id="quality-only",
    ):
        with pytest.raises(eval_service.EvalMetricIncompleteError) as caught:
            await eval_service.run_eval(db, kb_id, **kwargs)
    assert caught.value.quality_only
    assert str(caught.value) == "eval_metric_incomplete"
    assert caught.value.metrics["answer_correctness"] == 1.0
    assert caught.value.details[0]["metric_unscored_reasons"] == {
        "citation_accuracy": "no_valid_citations",
    }


@pytest.mark.asyncio
async def test_cancelled_judge_retains_partial_evidence_under_deadline(monkeypatch, eval_fixture):
    clock = Clock()
    pacer = make_pacer(clock)
    db, kb_id, kwargs = eval_fixture("合成断言成立 [1]。", pacer)
    waiting = asyncio.Event()
    calls = 0

    async def judge(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            waiting.set()
            await asyncio.Event().wait()
        return True

    install_judge(monkeypatch, before=judge)
    with use_scoring_deadline(
        case_deadline=clock() + 900, budget_day_deadline=clock() + 1800,
        pacer=pacer, request_id="cancelled-case",
    ):
        task = asyncio.create_task(eval_service.run_eval(db, kb_id, **kwargs))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert caught.value.eval_partial_metrics["faithfulness"] == 1.0
    assert caught.value.eval_partial_metrics["citation_coverage"] == 1.0
    assert caught.value.eval_partial_details[0]["metric_unscored_reasons"][
        "answer_relevancy"
    ] == "eval_scoring_cancelled"
    assert db.added == []


@pytest.mark.asyncio
async def test_http_200_invalid_judge_json_remains_a_scoring_error(monkeypatch, eval_fixture):
    clock = Clock()
    pacer = make_pacer(clock)
    db, kb_id, kwargs = eval_fixture("合成断言成立 [1]。", pacer)
    client_type = httpx.AsyncClient
    attempts = []

    def respond(request):
        attempts.append(request)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "", "reasoning_content": "private-reasoning"},
                         "finish_reason": "length"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 256},
        })

    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", partial(
        client_type, transport=httpx.MockTransport(respond),
    ))
    llm = openai_compatible.OpenAICompatibleLLM(
        "https://fixture.invalid/v1", "fixture-key", "fixture-model", max_output_tokens=256,
    )
    monkeypatch.setattr(eval_metrics, "get_llm", lambda *args, **kwargs: llm)
    with use_scoring_deadline(
        case_deadline=clock() + 900, budget_day_deadline=clock() + 1800,
        pacer=pacer, request_id="invalid-json",
    ), openai_compatible.use_llm_http_hooks(pacer.hooks()):
        with pytest.raises(eval_service.EvalScoringError) as caught:
            await eval_service.run_eval(db, kb_id, **kwargs)
    assert caught.value.code == "eval_judge_invalid_response"
    assert len(attempts) == 1  # Invalid successful responses are never retried.
    assert pacer.records[-1]["http_status"] == 200
    assert pacer.records[-1]["finish_reason"] == "length"
    assert pacer.records[-1]["usage"] == {"prompt_tokens": 30, "completion_tokens": 256}
    assert "private-reasoning" not in str(pacer.records)
    assert caught.value.metrics["context_precision"] == 0.5
    assert caught.value.metrics["citation_coverage"] == 1.0
    assert db.added == []


@pytest.mark.asyncio
async def test_eval_run_hands_the_question_rubric_to_the_correctness_judge(
    monkeypatch, eval_fixture,
):
    clock = Clock()
    pacer = make_pacer(clock)
    db, kb_id, kwargs = eval_fixture("合成断言成立 [1]。", pacer)
    question = db.scalars.return_value[0]
    question.scoring_rubric = {"required": ["按合成证据执行"], "optional": [], "forbidden": []}
    judge = install_judge(monkeypatch)
    run = await eval_service.run_eval(db, kb_id, **kwargs)
    assert run.status == "completed"
    joint_calls = [call.args[0] for call in judge.await_args_list
                   if "semantic_refusal" in call.args[0][0]["content"]]
    assert len(joint_calls) == 1
    assert eval_metrics.RUBRIC_CORRECTNESS_TASK in joint_calls[0][0]["content"]
    assert "必答要点:按合成证据执行" in joint_calls[0][1]["content"]
