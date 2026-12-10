"""Synthetic regressions for first-turn planning and evidence-first context."""

import json
from dataclasses import replace
from types import SimpleNamespace
import uuid

import pytest

from app.observability.execution_meter import MeteredEmbedding, MeteredLLM
from app.providers.base import LLMResult
from app.rag.execution import (
    RagCompleted, RagCorrectionStart, RagDelta, RagExecutionDependencies,
    RagExecutionEngine, RagExecutionRequest, RagProgress,
)
from app.rag.generator import FALLBACK_NO_CONTEXT
from app.rag.prompt import _messages_tokens, build_chat_messages_with_budget, system_prompt
from app.rag.verifier import VerificationResult
from app.retrieval.vector_search import Candidate

# The default answer profile (candidate-v4) has a longer system prompt than the
# baseline-v3 one these budgets were calibrated on; add the difference so each
# budget keeps the same room for evidence, history and memories.
PROMPT_EXTRA = _messages_tokens([{"role": "system", "content": system_prompt("candidate-v4")}]) - (
    _messages_tokens([{"role": "system", "content": system_prompt("baseline-v3")}])
)


def candidate(content="员工须绑定 MFA。", **kwargs):
    return Candidate(
        chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(), seq=0, content=content, heading_path="VPN",
        page_from=1, page_to=1, score=0.9, **kwargs,
    )


def request(question="VPN 的申请条件、步骤和异常处理", **settings):
    return RagExecutionRequest(
        db=SimpleNamespace(), question=question, kb_ids=[uuid.uuid4()], history=[], memories=[],
        runtime_settings={"enable_agentic": True, "enable_query_rewrite": True,
                          "enable_verifier": True, "enable_regenerate": True,
                          "rerank_provider": "none", "max_prompt_tokens": 1200,
                          "max_generation_context_chunks": 3, **settings},
    )


class LLM:
    def __init__(self, content):
        self.content = content

    async def generate(self, messages, **kwargs):
        return LLMResult(content=self.content)


class Embedding:
    async def embed(self, texts):
        return [[0.0] for _ in texts]


def delivered(events):
    text = ""
    for event in events:
        if isinstance(event, RagCorrectionStart):
            text = ""
        elif isinstance(event, RagDelta):
            text += event.delta
    return text


@pytest.mark.asyncio
async def test_complex_first_question_plans_before_retrieval_and_reuses_router_on_recovery():
    calls = []
    queries_seen = []
    verifier_questions = []
    original = request()
    facets = ["VPN 申请条件", "VPN 申请步骤", "VPN 异常处理"]
    evidence = candidate(query_ranks={facets[0]: 1, facets[1]: 1})

    def factory(settings, *, purpose, **kwargs):
        calls.append(purpose)
        content = {
            "router": json.dumps({"standalone_question": "不可用较窄的问题取代首问",
                                  "queries": [facets[0], " " + facets[0], None,
                                              facets[1], facets[2]]}),
            "chat": "员工须绑定 MFA [1]。",
            "regenerate": "员工须绑定 MFA [1]。异常由服务台处理 [2]。",
        }[purpose]
        return MeteredLLM(LLM(content), purpose=purpose)

    async def retrieve(db, queries, kb_ids, **kwargs):
        calls.append("retrieve")
        queries_seen.append(queries)
        assert kb_ids == original.kb_ids
        assert kwargs["return_pool"] is True
        await MeteredEmbedding(Embedding()).embed(queries)
        if len(queries_seen) == 1:
            return [evidence]
        return [evidence, candidate("异常由服务台处理。", query_ranks={facets[2]: 1})]

    async def verify(answer, candidates, **kwargs):
        verifier_questions.append(kwargs["question"])
        await MeteredLLM(LLM("{}"), purpose="verifier").generate([])
        if len(verifier_questions) == 1:
            return VerificationResult(
                answer=FALLBACK_NO_CONTEXT, supported=False, status="partial", confidence=0.35,
                citations=[], reason="coverage_incomplete", coverage="partial",
                verification_mode="llm_batch", claims_total=1, claims_supported=1,
                missing_questions=[facets[2]],
            )
        return VerificationResult(
            answer=answer, supported=True, status="supported", confidence=0.9,
            citations=candidates, reason="supported", coverage="complete",
            verification_mode="llm_batch", claims_total=2, claims_supported=2,
        )

    engine = RagExecutionEngine(dependencies=RagExecutionDependencies(
        llm_factory=factory, retrieve_many=retrieve, verify_with_llm=verify,
    ))
    events = [event async for event in engine.stream(original)]
    completed = next(event for event in events if isinstance(event, RagCompleted))
    assert calls == ["router", "retrieve", "chat", "retrieve", "regenerate"]
    assert queries_seen == [facets, [facets[2]]]
    assert verifier_questions == [original.question, original.question]
    # candidate-v4 appends the correction feedback after the original turn.
    assert original.question in completed.messages[-2]["content"]
    assert completed.execution["model_calls"] == 7
    assert completed.execution["calls_by_purpose"]["router"] == 1
    assert completed.execution["path"] == "corrected"
    assert delivered(events) == completed.answer


@pytest.mark.asyncio
@pytest.mark.parametrize("settings,limit,expect_plan", [
    ({}, 4, True),
    ({}, 3, False),
    ({"enable_agentic": False}, 7, False),
    ({"enable_query_rewrite": False}, 7, False),
    ({"rerank_provider": "api"}, 4, False),
])
async def test_first_turn_planning_respects_flags_and_reserves_generation_calls(settings, limit, expect_plan):
    purposes = []
    evidence = candidate()

    def factory(runtime, *, purpose, **kwargs):
        purposes.append(purpose)
        text = ('{"queries":["VPN 条件","VPN 步骤","VPN 异常"]}'
                if purpose == "router" else "员工须绑定 MFA [1]。")
        return MeteredLLM(LLM(text), purpose=purpose)

    async def retrieve(db, queries, kb_ids, **kwargs):
        await MeteredEmbedding(Embedding()).embed(queries)
        return [evidence]

    async def verify(answer, candidates, **kwargs):
        await MeteredLLM(LLM("{}"), purpose="verifier").generate([])
        return VerificationResult(answer, True, "supported", 0.9, candidates,
                                  "supported", coverage="complete")

    engine = RagExecutionEngine(call_limit=limit, dependencies=RagExecutionDependencies(
        llm_factory=factory, retrieve_many=retrieve, verify_with_llm=verify,
    ))
    events = [event async for event in engine.stream(request(**settings))]
    result = events[-1]
    assert isinstance(result, RagCompleted)
    assert ("router" in purposes) is expect_plan
    assert result.execution["model_calls"] == 3 + int(expect_plan)
    assert result.execution["path"] == ("complex_planned" if expect_plan else "direct")
    assert result.verification.supported


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["broken JSON", '{"queries":[null,{},7]}', '{"queries":42}'])
async def test_malformed_plans_fall_back_to_original_question(payload):
    engine = RagExecutionEngine(dependencies=RagExecutionDependencies(
        llm_factory=lambda *args, **kwargs: LLM(payload),
    ))
    original = request()
    plan = await engine._stage_plan(original)
    assert plan.queries == [original.question]
    assert plan.question == original.question


@pytest.mark.parametrize("question,complex_expected", [
    ("VPN 的申请条件、步骤和异常处理", True),
    ("申请条件和异常处理分别是什么？", True),
    ("What are the VPN eligibility requirements and the exception process?", True),
    ("报销流程需要多长时间？", False),
    ("VPN 申请流程的时间要求", False),
    ("What is the processing fee?", False),
    ("The role of the steps", False),
    ("怎么申请 VPN？", False),
])
def test_evidence_facets_only_count_as_complex_when_coordinated(question, complex_expected):
    from app.rag.execution import _has_multiple_question_facets

    assert _has_multiple_question_facets(question) is complex_expected


@pytest.mark.asyncio
async def test_history_is_required_only_when_no_planner_resolved_the_reference():
    history = [{"role": "user", "content": "VPN 申请？"},
               {"role": "assistant", "content": "VPN 申请需要绑定 MFA。"}]
    original = replace(request("它的异常如何处理？"), history=history)
    unresolved = RagExecutionEngine(dependencies=RagExecutionDependencies(
        llm_factory=lambda *args, **kwargs: LLM("broken JSON"),
    ))
    resolved = RagExecutionEngine(dependencies=RagExecutionDependencies(
        llm_factory=lambda *args, **kwargs: LLM(json.dumps(
            {"standalone_question": "VPN 申请的异常如何处理？", "queries": ["VPN 申请异常处理"]},
        )),
    ))
    disabled = replace(original, runtime_settings={**original.runtime_settings,
                                                   "enable_query_rewrite": False})
    assert (await unresolved._stage_plan(original)).history_required is True
    assert (await unresolved._stage_plan(disabled)).history_required is True
    planned = await resolved._stage_plan(original)
    assert planned.history_required is False
    assert planned.question == "VPN 申请的异常如何处理？"
    assert (await resolved._stage_plan(request())).history_required is False


@pytest.mark.asyncio
async def test_history_resolution_reaches_generation_and_verifier_with_long_dialogue():
    standalone = "VPN 申请的异常处理是什么？"
    evidence = candidate("VPN 申请异常由服务台处理。")
    observed = []

    class CapturingLLM(LLM):
        async def generate(self, messages, **kwargs):
            observed.append(messages[-1]["content"])
            return await super().generate(messages, **kwargs)

    def factory(runtime, *, purpose, **kwargs):
        if purpose == "router":
            return LLM(json.dumps({"standalone_question": standalone, "queries": [standalone]}))
        return CapturingLLM("VPN 申请异常由服务台处理 [1]。")

    async def retrieve(*args, **kwargs):
        return [evidence]

    async def verify(answer, candidates, **kwargs):
        assert kwargs["question"] == standalone
        return VerificationResult(answer, True, "supported", 0.9, candidates,
                                  "supported", coverage="complete")

    original = replace(request("它的异常如何处理？", max_prompt_tokens=600), history=[
        {"role": "user", "content": "VPN 申请？"},
        {"role": "assistant", "content": "无关旧对话。" * 1000},
    ])
    engine = RagExecutionEngine(dependencies=RagExecutionDependencies(
        llm_factory=factory, retrieve_many=retrieve, verify_with_llm=verify,
    ))
    events = [event async for event in engine.stream(original)]
    assert events[-1].verification.supported
    assert standalone in observed[0]
    assert evidence.content in observed[0]


def test_long_dialogue_and_preferences_do_not_displace_complete_current_evidence():
    candidates = [candidate("正式员工可申请，外包员工不适用。"),
                  candidate("先绑定 MFA，再提交申请。异常由服务台处理。")]
    question = "VPN 的申请条件、步骤和异常处理"
    _, alone = build_chat_messages_with_budget(question, candidates, max_prompt_tokens=600 + PROMPT_EXTRA)
    messages, trace = build_chat_messages_with_budget(
        question, candidates, max_prompt_tokens=600 + PROMPT_EXTRA,
        history=[{"role": "user", "content": "旧问题" * 1000},
                 {"role": "assistant", "content": "旧答复" * 1000}],
        memories=[{"key": "response_style", "value": "详细", "memory_type": "preference"}],
    )
    assert trace["_packed_candidates"] == alone["_packed_candidates"] == candidates
    assert trace["actual_prompt_tokens"] <= 600 + PROMPT_EXTRA
    assert "外包员工不适用。" in messages[-1]["content"]
    assert "[2]" in messages[-1]["content"]
    assert trace["history_tokens"] == 0


def test_query_representatives_survive_token_and_chunk_limits_using_complete_alternatives():
    oversized = candidate("条件说明。" * 1000, query_ranks={"条件": 1})
    distracting = candidate("费用说明。", query_ranks={"条件": 5})
    core = candidate("只有正式员工可以申请。", query_ranks={"条件": 2})
    exception = candidate("外包员工必须改走合作方通道。", query_ranks={"异常": 1})
    messages, trace = build_chat_messages_with_budget(
        "VPN 申请条件和异常处理", [oversized, distracting, core, exception],
        max_prompt_tokens=600 + PROMPT_EXTRA, max_context_chunks=2, evidence_queries=["条件", "异常", "空查询"],
    )
    assert trace["_packed_candidates"] == [core, exception]
    assert [row["status"] for row in trace["query_coverage"]] == [
        "represented", "represented", "unrepresented",
    ]
    assert trace["query_coverage"][0]["evidence"] == [{"citation": 1, "query_rank": 2}]
    assert trace["query_coverage"][1]["evidence"] == [{"citation": 2, "query_rank": 1}]
    assert "费用说明" not in messages[-1]["content"]
    assert trace["actual_prompt_tokens"] <= 600 + PROMPT_EXTRA


def test_neighbours_take_their_own_slots_and_never_displace_hits():
    # Six hits and the strongest two carry neighbours; with a limit of six the
    # neighbours must not push hits 3–6 out, and a neighbour whose seed did
    # not make it in is dropped with it.
    hits = [candidate(f"命中 {index}。") for index in range(6)]
    neighbours = [
        candidate("前提条件。", neighbor_of=hits[0].chunk_id),
        candidate("例外情形。", neighbor_of=hits[1].chunk_id),
    ]
    ordered = [hits[0], neighbours[0], hits[1], neighbours[1], *hits[2:]]
    _, trace = build_chat_messages_with_budget(
        "报销条件", ordered, max_prompt_tokens=2000, max_context_chunks=6,
    )
    assert trace["_packed_candidates"] == ordered
    orphan = candidate("孤儿邻段。", neighbor_of=uuid.uuid4())
    _, trace = build_chat_messages_with_budget(
        "报销条件", [*ordered, orphan], max_prompt_tokens=2000, max_context_chunks=6,
    )
    assert trace["_packed_candidates"] == ordered


def test_long_representative_leaves_budget_for_other_query_when_shorter_alternative_exists():
    long = candidate("申请条件。" * 65, query_ranks={"条件": 1})
    short = candidate("申请条件是正式员工。", query_ranks={"条件": 2})
    other = candidate("异常处理。" * 45, query_ranks={"异常": 1})
    _, trace = build_chat_messages_with_budget(
        "申请条件和异常处理", [long, short, other], max_prompt_tokens=700 + PROMPT_EXTRA,
        max_context_chunks=2, evidence_queries=["条件", "异常"],
    )
    assert trace["_packed_candidates"] == [short, other]
    assert trace["actual_prompt_tokens"] <= 700 + PROMPT_EXTRA


def test_unresolved_reference_keeps_bounded_recent_context_without_citing_history():
    history = [{"role": "user", "content": "VPN 申请怎么做？"},
               {"role": "assistant", "content": "VPN 申请的解释。" * 1000}]
    core = candidate("异常由服务台处理。")
    messages, trace = build_chat_messages_with_budget(
        "它的异常如何处理？", [core], history=history, history_required=True,
        max_prompt_tokens=700 + PROMPT_EXTRA,
    )
    assert any(row["content"] == history[0]["content"] for row in messages)
    assert 0 < trace["history_tokens"] <= 256
    assert trace["_packed_candidates"] == [core]
    assert trace["actual_prompt_tokens"] <= 700 + PROMPT_EXTRA


@pytest.mark.asyncio
async def test_unfittable_evidence_reports_budget_gap_without_generating_or_recovering():
    core = candidate("允许申请。" * 1000 + "但外包员工一律不得申请。")

    async def retrieve(*args, **kwargs):
        return [core]

    def unexpected(*args, **kwargs):
        raise AssertionError("No provider call may consume an unsafe evidence prefix")

    engine = RagExecutionEngine(dependencies=RagExecutionDependencies(
        llm_factory=unexpected, retrieve_many=retrieve,
    ))
    events = [event async for event in engine.stream(request("谁可以申请？", max_prompt_tokens=600))]
    result = events[-1]
    assert result.answer == FALLBACK_NO_CONTEXT
    assert result.verification.reason == "context_budget_exhausted"
    assert result.execution["degraded_reason"] == "context_budget_exhausted"
    assert result.execution["model_calls"] == 0
    assert result.candidates == []
    assert delivered(events) == result.answer


@pytest.mark.asyncio
async def test_complete_answer_renumbers_nonsequential_references_and_replaces_stream():
    candidates = [candidate("步骤是提交申请。"), candidate("无关说明。"), candidate("员工必须绑定 MFA。")]

    async def retrieve(*args, **kwargs):
        return candidates

    engine = RagExecutionEngine(dependencies=RagExecutionDependencies(
        llm_factory=lambda *args, **kwargs: LLM("员工必须绑定 MFA [3]。步骤是提交申请 [1]。须绑定 MFA [3]。"),
        retrieve_many=retrieve,
    ))
    events = [event async for event in engine.stream(request(
        "VPN 怎么申请？", enable_agentic=False, enable_verifier=False,
    ))]
    result = events[-1]
    assert result.answer == "员工必须绑定 MFA [1]。步骤是提交申请 [2]。须绑定 MFA [1]。"
    assert result.verification.answer == result.answer
    assert result.verification.citations == [candidates[2], candidates[0]]
    assert result.execution["corrections"] == 0
    assert any(isinstance(event, RagCorrectionStart) for event in events)
    assert delivered(events) == result.answer
    context = next(event.details for event in events
                   if isinstance(event, RagProgress) and event.stage == "context_packed")
    assert context["evidence_kept"] == 3
