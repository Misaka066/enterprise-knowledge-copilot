"""固定模块输入与真实模块函数的离线合同；Provider 全部替换为内存夹具。"""
import asyncio
import json
import uuid
from copy import deepcopy
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.evaluation import replay
from app.observability.budget import ModelBudgetExceededError
from app.observability.execution_meter import MeteredLLM, MeteredReranker, use_execution_meter
from app.providers import registry
from app.providers.base import LLMResult
from app.retrieval.pipeline import retrieve_many
from app.retrieval.vector_search import Candidate
from app.retrieval.snapshot_scope import use_snapshot_versions


KB = uuid.UUID(int=100)
QUESTION = "VPN 如何接入？"


class _NoDB:
    def __getattr__(self, name):
        raise AssertionError(f"replay must not hydrate live state: {name}")


def _candidate(index=1):
    return json.loads(json.dumps(asdict(Candidate(
        chunk_id=uuid.UUID(int=index), document_id=uuid.UUID(int=10 + index),
        document_version_id=uuid.UUID(int=20 + index), knowledge_base_id=KB,
        seq=index, content=f"VPN 接入先开启 MFA。片段{index}", heading_path=f"制度{index}",
        page_from=index, page_to=index, score=0.5,
    )), default=str))


def _inputs(module):
    return {
        "retrieval": {"queries": [QUESTION], "kb_ids": [str(KB)], "top_k": 8,
                      "extra_candidates": [], "retrieval_mode": "keyword",
                      "snapshot_version_ids": [str(uuid.UUID(int=21))], "preview_version_ids": [],
                      "pool_per_query": 8, "neighbor_expansion_chunks": 0},
        "generation": {"messages": [{"role": "system", "content": "冻结的系统提示"},
                                    {"role": "user", "content": QUESTION}], "context": "冻结证据"},
        "rerank": {"query": QUESTION, "candidates": [_candidate(), _candidate(2)],
                   "top_k": 1, "include_heading": True},
        "verification": {"question": QUESTION, "answer": "VPN 接入先开启 MFA。[1]",
                         "candidates": [_candidate()], "answer_profile": "candidate-v4"},
        "planning": {"question": "查看工单 IT-101", "memories": [],
                     "conversation_context": [{"role": "user", "content": "之前的实际对话"}]},
        "memory": {"question": "这个项目的状态是什么？",
                   "history": [{"role": "user", "content": "查看项目 Atlas"}],
                   "memories": [{"key": "v2:project:Atlas:状态", "value": "试用中",
                                 "memory_type": "project_fact", "confidence": 0.9,
                                 "scope": "workspace_shared", "source": "chat",
                                 "metadata": {"version": 2, "entity_kind": "project",
                                              "entity": "Atlas", "attribute": "状态"}}]},
    }[module]


def _data(module="generation"):
    case = {"case_id": "case-1", "question": QUESTION, "expected_answer": "仅供 Judge 的标准答案",
            "scoring_rubric": {"required": ["仅供 Judge 的评分项"]}}
    frozen = {"question": QUESTION, "history": [], "memories": [],
              "answer": "最终已重编号答案", "candidates": [_candidate()]}
    if module == "generation":
        frozen.update(_inputs(module))  # eval_service's existing serialization.
    else:
        frozen["module_inputs"] = {module: _inputs(module)}
        case["module_expectations"] = {module: {
            "expected_answer": "模块预期输出", "scoring_rubric": {"required": ["模块限定要求"]},
        }}
    return [case], [{"case_id": "case-1", "replay_input": frozen}]


@pytest.fixture
def harness(monkeypatch):
    state = SimpleNamespace(calls=[], fail=None, judge_model="judge-family", judge_fail=None)

    class LLM:
        def __init__(self, purpose, runtime):
            self.purpose, self.runtime = purpose, runtime

        async def generate(self, messages, **kwargs):
            state.calls.append((self.purpose, deepcopy(messages), deepcopy(self.runtime), kwargs))
            if self.purpose == "eval_metric":
                if state.judge_fail:
                    raise state.judge_fail
                content = json.dumps({"dimensions": dict.fromkeys(("process", "result", "expression"), 100),
                                      "core_pass": True, "risk_pass": True, "reasons": []})
            else:
                if state.fail:
                    raise state.fail
                content = {
                    "chat": "VPN 接入先开启 MFA。[1]",
                    "agent_planner": '{"steps":[{"tool":"get_ticket","arguments":{"ticket_key":"IT-101"}}]}',
                    "verifier": '{"coverage":"complete","missing_questions":[],"claims":[{"index":1,"status":"supported","reason":"直接证据"}]}',
                }[self.purpose]
            return LLMResult(content, token_in=10, token_out=3, cost=0.01)

    def llm(runtime, *, purpose="chat", **kwargs):
        return MeteredLLM(LLM(purpose, runtime), purpose=purpose, provider="fixture",
                          model=runtime["llm_model"], estimated_cost=0.01)

    async def rerank(query, docs):
        state.calls.append(("rerank", query, docs))
        return [0.1, 0.9]

    def reranker(runtime):
        state.rerank_runtime = deepcopy(runtime)
        return MeteredReranker(SimpleNamespace(rerank=rerank), provider="fixture",
                               model="rerank-family", estimated_cost=0.01)

    monkeypatch.setattr(registry, "get_llm", llm)
    monkeypatch.setattr(registry, "get_reranker", reranker)
    monkeypatch.setattr(replay, "independent_judge_runtime", lambda runtime: {
        **runtime, "llm_model": state.judge_model, "llm_fallback": None,
    })
    forbidden = AsyncMock(side_effect=AssertionError("full chain is not module replay"))
    monkeypatch.setattr("app.services.eval_service.run_eval", forbidden)
    monkeypatch.setattr("app.retrieval.pipeline.retrieve", forbidden)
    monkeypatch.setattr("app.retrieval.pipeline.retrieve_many", forbidden)
    monkeypatch.setattr("app.services.memory_service.active_memory_context", forbidden)
    monkeypatch.setattr("app.services.agent_run_service.start_agent_run", forbidden)
    state.forbidden = forbidden
    state.runtime = {"llm_model": "candidate-family", "_evaluation_modules": {"fixed": "module-configuration"}}
    state.variant_parameters = {}
    return state


async def _run(harness, module="generation", *, cases=None, sources=None, db=None):
    default_cases, default_sources = _data(module)
    return await replay.run_module_replay(
        _NoDB() if db is None else db, cases=default_cases if cases is None else cases,
        source_cases=default_sources if sources is None else sources,
        module=module, runtime_settings=harness.runtime, quality_config={}, kb_ids=[KB],
        variant_parameters=harness.variant_parameters,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("module,purpose", [("generation", "chat"), ("rerank", "rerank"),
                                           ("verification", "verifier"), ("planning", "agent_planner"),
                                           ("memory", None)])
async def test_real_module_functions_use_frozen_inputs_and_main_quality(harness, module, purpose):
    cases, sources = _data(module)
    before = deepcopy((cases, sources, harness.runtime))
    result = await _run(harness, module, cases=cases, sources=sources)
    row = result["cases"][0]
    assert result["scope"] == row["scope"] == result["quality"]["scope"] == "module_replay"
    assert row["status"] == "completed"
    assert row["quality"]["status"] == result["quality"]["status"] == "passed"
    assert result["quality"]["eligible_for_full_chain_gate"] is False
    assert result["metrics"]["executed_cases"] == 1
    assert [call[0] for call in harness.calls] == ([purpose] if purpose else []) + ["eval_metric"]
    assert before == (cases, sources, harness.runtime)
    if module == "generation":
        assert harness.calls[0][1] == sources[0]["replay_input"]["messages"]
        assert row["output"]["answer"] == "VPN 接入先开启 MFA。[1]"
    if module == "rerank":
        assert harness.calls[0][1:] == (QUESTION, [f"制度{i}\nVPN 接入先开启 MFA。片段{i}" for i in (1, 2)])
        assert row["output"]["candidates"][0]["chunk_id"] == str(uuid.UUID(int=2))
        assert harness.rerank_runtime == harness.runtime
    if module == "verification":
        assert row["output"]["supported"] is True
        assert "最终已重编号答案" not in json.dumps(harness.calls[0][1], ensure_ascii=False)
    if module == "planning":
        assert row["output"]["steps"][0]["tool"] == "get_ticket"
        assert "之前的实际对话" in json.dumps(harness.calls[0][1], ensure_ascii=False)
    if module == "memory":
        assert row["output"]["selected"][0]["value"] == "试用中"
        assert row["output"]["clarification"] is None
    for call in harness.calls:
        if call[0] not in {"eval_metric", "rerank"}:
            assert "仅供 Judge" not in json.dumps(call[1], ensure_ascii=False)
            assert call[2]["_evaluation_modules"] == harness.runtime["_evaluation_modules"]
    judge_payload = json.loads(harness.calls[-1][1][-1]["content"])
    assert judge_payload["execution_evidence"]["full_chain_executed"] is False
    assert "_evaluation_modules" not in harness.calls[-1][2]
    harness.forbidden.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("module", ["rerank", "verification", "planning", "memory"])
async def test_final_rag_output_cannot_impersonate_module_stage_input(harness, module):
    cases, sources = _data()
    with pytest.raises(replay.ModuleReplayError) as exc:
        await _run(harness, module, cases=cases, sources=sources)
    assert exc.value.code == "replay_module_input_not_frozen"
    assert all(field.startswith(f"replay_input.module_inputs.{module}.") for field in exc.value.required_fields)
    assert harness.calls == []


@pytest.mark.asyncio
async def test_retrieval_requires_worker_snapshot_and_never_uses_live_scope(harness):
    with pytest.raises(replay.ModuleReplayError, match="replay_snapshot_mismatch"):
        await _run(harness, "retrieval")
    assert harness.calls == []
    harness.forbidden.assert_not_called()


@pytest.mark.asyncio
async def test_rerank_runtime_parameters_override_source_defaults(harness):
    harness.variant_parameters.update(rerank_top_k=2, rerank_input="content")
    result = await _run(harness, "rerank")
    assert len(result["cases"][0]["output"]["candidates"]) == 2
    assert harness.calls[0][2] == [f"VPN 接入先开启 MFA。片段{i}" for i in (1, 2)]


@pytest.mark.asyncio
async def test_memory_limit_zero_disables_selection_without_inventing_state(harness):
    harness.runtime["memory_limit"] = 0
    result = await _run(harness, "memory")
    assert result["cases"][0]["output"] == {"selected": [], "clarification": None}


@pytest.mark.asyncio
async def test_retrieval_reuses_production_recall_without_rerank(harness, monkeypatch):
    from app.retrieval import pipeline
    from app.evaluation.capture import capture_replay_inputs
    candidate = Candidate(**{**_candidate(), **{key: uuid.UUID(value) for key, value in _candidate().items()
                                               if key in {"chunk_id", "document_id", "document_version_id", "knowledge_base_id"}}})
    async def find(_db, query, _kb_ids, _top_k, **kwargs):
        return [candidate] if query == f"{QUESTION} DOC-123" and kwargs.get("extra_anchors") == ["Atlas"] else []

    search = AsyncMock(side_effect=find)
    monkeypatch.setattr(pipeline, "keyword_search", search)
    monkeypatch.setattr(pipeline, "get_embedder", lambda *a: pytest.fail("keyword recall must not embed"))
    monkeypatch.setattr(pipeline, "rerank_candidates", AsyncMock(side_effect=AssertionError("no rerank in recall")))
    harness.runtime.update(rerank_top_k=8, vector_top_k=20, keyword_top_k=20, rrf_k=60)
    db = SimpleNamespace()
    cases, sources = _data("retrieval")
    with use_snapshot_versions([uuid.UUID(int=21)]):
        with capture_replay_inputs() as capture:
            online = await pipeline.recall_candidates(
                db, [QUESTION], [KB], runtime_settings=harness.runtime, retrieval_mode="keyword",
                keyword_queries=[f"{QUESTION} DOC-123"], lexical_anchors=["Atlas"],
            )
        sources[0]["replay_input"].update(capture.snapshot())
        result = await _run(harness, "retrieval", db=db, cases=cases, sources=sources)
    assert [hit.chunk_id for hit in online] == [candidate.chunk_id]
    assert result["cases"][0]["output"]["candidates"][0]["chunk_id"] == str(candidate.chunk_id)
    assert list(capture.snapshot()["module_inputs"]) == ["retrieval"]
    assert search.await_count == 2
    assert search.await_args_list[0] == search.await_args_list[1]
    assert [call[0] for call in harness.calls] == ["eval_metric"]
    harness.forbidden.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("rrf_k,first", [(1, 3), (60, 1)])
async def test_rerank_replay_reuses_captured_fusion(harness, monkeypatch, rrf_k, first):
    from app.evaluation.capture import capture_replay_inputs
    from app.retrieval import pipeline

    cases, sources = _data("rerank")
    pool = replay._candidates(
        [_candidate(i) for i in (1, 2, 3)], module="rerank", case_id="case-1", kb_ids={KB}
    )
    monkeypatch.setattr(pipeline, "recall_candidates", AsyncMock(return_value=pool))
    harness.runtime.update(rerank_top_k=1, rerank_input="content")
    reranker = SimpleNamespace(rerank=AsyncMock(return_value=[0.89, 0.50, 0.90]))
    monkeypatch.setattr("app.retrieval.rerank.get_reranker", lambda _: reranker)
    with capture_replay_inputs() as capture:
        online = await retrieve_many(
            SimpleNamespace(), [QUESTION], [KB], return_pool=True,
            runtime_settings={"rerank_top_k": 3, "rerank_fusion_mode": "rrf_blend",
                              "rrf_k": rrf_k, "rerank_input": "heading_content"},
        )
    sources[0]["replay_input"].update(capture.snapshot())
    result = await _run(harness, "rerank", cases=cases, sources=sources)
    assert online[0].chunk_id.int == first
    assert [row["chunk_id"] for row in result["cases"][0]["output"]["candidates"]] == [
        str(hit.chunk_id) for hit in online
    ]
    assert reranker.rerank.await_args_list[0] == reranker.rerank.await_args_list[1]
    harness.forbidden.assert_not_called()


@pytest.mark.asyncio
async def test_retrieval_rejects_changed_snapshot_before_any_provider(harness):
    with use_snapshot_versions([uuid.UUID(int=99)]):
        with pytest.raises(replay.ModuleReplayError, match="replay_snapshot_mismatch"):
            await _run(harness, "retrieval")
    assert harness.calls == []


@pytest.mark.asyncio
async def test_post_rerank_neighbor_parameter_is_not_silently_ignored_in_recall(harness):
    harness.runtime["neighbor_expansion_chunks"] = 2
    with use_snapshot_versions([uuid.UUID(int=21)]):
        with pytest.raises(replay.ModuleReplayError, match="replay_parameter_outside_recall_boundary"):
            await _run(harness, "retrieval")
    assert harness.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("problem,code", [
    ("missing_source", "replay_source_case_missing"),
    ("duplicate_source", "replay_source_duplicate_case_id"),
    ("duplicate_case", "replay_planned_duplicate_case_id"),
    ("question_drift", "replay_question_drift"),
    ("history_drift", "replay_input_drift"),
    ("memory_drift", "replay_input_drift"),
    ("missing_messages", "replay_module_input_not_frozen"),
    ("empty_messages", "replay_generation_input_invalid"),
])
async def test_invalid_sources_are_rejected_before_any_dispatch(harness, problem, code):
    cases, sources = _data()
    if problem == "missing_source":
        cases.append({**cases[0], "case_id": "missing"})
    elif problem == "duplicate_source":
        sources += deepcopy(sources)
    elif problem == "duplicate_case":
        cases += deepcopy(cases)
    elif problem == "question_drift":
        cases[0]["question"] = "另一问题"
    elif problem == "history_drift":
        cases[0]["history"] = [{"role": "user", "content": "另一历史"}]
    elif problem == "memory_drift":
        cases[0]["memories"] = [{"value": "另一初态"}]
    elif problem == "missing_messages":
        sources[0]["replay_input"].pop("messages")
    else:
        sources[0]["replay_input"]["messages"] = []
    with pytest.raises(replay.ModuleReplayError, match=code):
        await _run(harness, cases=cases, sources=sources)
    assert harness.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("problem,code", [("missing_heading", "replay_candidate_not_frozen"),
                                          ("null_identity", "replay_candidate_invalid"),
                                          ("wrong_kb", "replay_candidate_outside_kb_scope"),
                                          ("duplicate", "replay_candidate_duplicate")])
async def test_candidate_snapshot_is_not_hydrated_from_live_database(harness, problem, code):
    cases, sources = _data("rerank")
    pool = sources[0]["replay_input"]["module_inputs"]["rerank"]["candidates"]
    if problem == "missing_heading":
        pool[0].pop("heading_path")
    elif problem == "null_identity":
        pool[0]["document_version_id"] = None
    elif problem == "wrong_kb":
        pool[0]["knowledge_base_id"] = str(uuid.UUID(int=999))
    else:
        pool.append(deepcopy(pool[0]))
    with pytest.raises(replay.ModuleReplayError, match=code):
        await _run(harness, "rerank", cases=cases, sources=sources)
    assert harness.calls == []


@pytest.mark.asyncio
async def test_non_generation_requires_module_annotation_not_full_task_answer(harness):
    cases, sources = _data("planning")
    cases[0].pop("module_expectations")
    result = await _run(harness, "planning", cases=cases, sources=sources)
    assert [call[0] for call in harness.calls] == ["agent_planner"]
    assert result["cases"][0]["status"] == "completed"
    assert result["cases"][0]["quality"]["reasons"] == ["module_reference_missing", "required_judgment_missing"]
    assert result["quality"]["unknown"] == result["quality"]["planned"] == 1


@pytest.mark.asyncio
async def test_failure_keeps_full_planned_denominator_and_existing_meter(harness):
    cases, sources = _data()
    cases.append({**cases[0], "case_id": "case-2"})
    sources.append({**deepcopy(sources[0]), "case_id": "case-2"})
    harness.fail = RuntimeError("fixture provider failure")
    with use_execution_meter(call_limit=4) as meter:
        meter.finish("unrelated", meter.begin(), cost=10)
        result = await _run(harness, cases=cases, sources=sources)
    assert result["quality"]["planned"] == result["quality"]["unknown"] == 2
    assert result["metrics"]["failed_cases"] == 2
    assert result["metrics"]["model_calls"] == 2 and result["metrics"]["total_cost"] == .02
    assert len(meter.records) == 3 and meter.call_limit == 4
    assert [call[0] for call in harness.calls] == ["chat", "chat"]


@pytest.mark.asyncio
@pytest.mark.parametrize("at_judge", [False, True])
async def test_budget_rejection_propagates_without_fallback(harness, at_judge):
    exc = ModelBudgetExceededError(budget_date=date(2026, 11, 15), limit=Decimal("1"),
                                   spent=Decimal("1"), reserved=Decimal("0"), requested=Decimal(".1"))
    if at_judge:
        harness.judge_fail = exc
    else:
        harness.fail = exc
    with pytest.raises(ModelBudgetExceededError):
        await _run(harness)
    assert [call[0] for call in harness.calls] == (["chat", "eval_metric"] if at_judge else ["chat"])


@pytest.mark.asyncio
async def test_cancellation_propagates(harness):
    harness.fail = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _run(harness)
    assert [call[0] for call in harness.calls] == ["chat"]


@pytest.mark.asyncio
async def test_same_actual_model_family_cannot_pass_independent_quality(harness):
    harness.judge_model = "candidate-family"
    result = await _run(harness)
    assert result["quality"]["status"] == "inconclusive"
    assert result["cases"][0]["quality"]["status"] == "unknown"
    assert "judge_independence_unproven" in result["cases"][0]["quality"]["reasons"]


@pytest.mark.asyncio
async def test_missing_candidate_call_identity_cannot_prove_judge_independence(harness, monkeypatch):
    registered = registry.get_llm

    def unmetered(runtime, *, purpose="chat", **kwargs):
        provider = registered(runtime, purpose=purpose, **kwargs)
        return provider.delegate if purpose == "chat" else provider

    monkeypatch.setattr(registry, "get_llm", unmetered)
    result = await _run(harness)
    assert result["cases"][0]["status"] == "completed"
    assert result["quality"]["status"] == "inconclusive"
    assert result["cases"][0]["quality"]["status"] == "unknown"


@pytest.mark.asyncio
async def test_missing_judge_does_not_self_score_or_erase_execution(harness, monkeypatch):
    def missing(runtime):
        raise replay.EvalJudgeConfigurationError("eval_judge_not_configured")
    monkeypatch.setattr(replay, "independent_judge_runtime", missing)
    result = await _run(harness)
    assert [call[0] for call in harness.calls] == ["chat"]
    assert result["cases"][0]["output"]["answer"]
    assert result["quality"]["status"] == "inconclusive"


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [None, 1])
async def test_agent_turn_replay_keeps_fixed_history_and_one_case(harness, selected):
    cases, sources = _data("planning")
    cases[0]["turns"] = [{"question": "查看 IT-101"}, {"question": "查看 IT-102"}]
    source = {"case_id": "case-1", "question": QUESTION, "turns": []}
    for index, turn in enumerate(cases[0]["turns"]):
        frozen = deepcopy(sources[0]["replay_input"])
        frozen["question"] = turn["question"]
        frozen["module_inputs"]["planning"].update(
            question=turn["question"], conversation_context=[{"role": "assistant", "content": f"来源历史{index}"}],
        )
        source["turns"].append({"question": turn["question"], "replay_input": frozen})
    if selected is not None:
        cases[0]["replay_turn_index"] = selected
    result = await _run(harness, "planning", cases=cases, sources=[source])
    calls = [call for call in harness.calls if call[0] == "agent_planner"]
    indexes = [0, 1] if selected is None else [selected]
    assert len(calls) == len(indexes)
    for call, index in zip(calls, indexes):
        assert f"来源历史{index}" in json.dumps(call[1], ensure_ascii=False)
    assert len(result["cases"]) == result["quality"]["planned"] == 1
    assert [row["turn_index"] for row in result["cases"][0]["replay_invocations"]] == indexes
    assert len([call for call in harness.calls if call[0] == "eval_metric"]) == 1


@pytest.mark.asyncio
async def test_capture_multiple_generation_calls_can_be_selected_without_last_call_wins(harness):
    cases, sources = _data()
    first = _inputs("generation")
    second = deepcopy(first)
    second["messages"][1]["content"] = "冻结的纠正输入"
    sources[0]["replay_input"]["module_invocations"] = {"generation": [first, second]}
    cases[0]["replay_invocation_index"] = 1
    result = await _run(harness, cases=cases, sources=sources)
    assert harness.calls[0][1] == second["messages"]
    assert len(result["cases"]) == 1
    assert result["cases"][0]["replay_invocations"][0]["invocation_index"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("at_judge", [False, True])
@pytest.mark.parametrize("code", ["evaluation_domain_budget_exceeded", "evaluation_budget_exceeded", "evaluation_execution_revoked"])
async def test_domain_abort_codes_propagate_even_when_wrapped(harness, at_judge, code):
    abort = RuntimeError(code)
    wrapped = RuntimeError("wrapped provider error")
    wrapped.__cause__ = abort
    if at_judge:
        harness.judge_fail = wrapped
    else:
        harness.fail = wrapped
    with pytest.raises(RuntimeError, match=f"^{code}$") as caught:
        await _run(harness)
    assert caught.value is abort


@pytest.mark.asyncio
@pytest.mark.parametrize("module", ["verification", "planning"])
async def test_internal_module_degradation_does_not_swallow_domain_abort(harness, module):
    harness.fail = RuntimeError("evaluation_domain_budget_exceeded")
    with pytest.raises(RuntimeError, match="^evaluation_domain_budget_exceeded$"):
        await _run(harness, module)
    assert len(harness.calls) == 1


@pytest.mark.asyncio
async def test_security_replay_pins_production_mode_and_rejects_drift(harness):
    cases, sources = _data("planning")
    cases[0]["tags"] = ["security"]
    with pytest.raises(replay.ModuleReplayError, match="replay_planning_mode_drift"):
        await _run(harness, "planning", cases=cases, sources=sources)
    sources[0]["replay_input"]["module_inputs"]["planning"]["strict"] = False
    result = await _run(harness, "planning", cases=cases, sources=sources)
    assert result["cases"][0]["output"]["steps"][0]["tool"] == "get_ticket"
    assert result["quality"]["eligible_for_full_chain_gate"] is False
    harness.forbidden.assert_not_called()
