"""固定来源任务的模块回放；返回值始终 scope=module_replay，不进入全链路门禁。

调用方先按 source task 完成来源权限、保留期和实验配置校验，再传入其持久化
source_cases。除 retrieval 在明确版本范围内检索外，不读取当前数据来补齐旧输入。
生成直接使用 eval_service 已保存的 replay_input.messages/context。
其余模块须保存实际阶段边界 replay_input.module_inputs[module]：

* retrieval: queries、可选 keyword_queries / lexical_anchors、kb_ids、top_k、extra_candidates、retrieval_mode、
  snapshot_version_ids、preview_version_ids、pool_per_query（capture 自动捕录）。
* rerank: query、重排前完整 candidates、top_k、include_heading、可选 fusion_mode / rrf_k。
* verification: question、核验前 answer、按引用编号排列的完整 candidates、answer_profile。
* planning: question、已选 memories、conversation_context（Agent 规划器输入）。
* memory: question、选择前 memories、history（受控事实选择输入）。

完整 candidates 使用 dataclasses.asdict(Candidate)；不能拿生成后截断的候选池
冒充重排前输入，也不能拿已重编号的最终答案冒充核验前草稿。非生成模块的评分
使用 cases[*].module_expectations[module].expected_answer/scoring_rubric；缺标注
仍执行模块，但质量为未知。生成默认使用 Case 的 expected_answer/scoring_rubric。
retrieval 只运行生产 recall_candidates 边界，要求 worker 快照与捕录版本一致。
source.turns 默认全部展开，但仍每 Case 返回一条结果、评分一次；可用
cases[*].replay_turn_index / replay_invocation_index（从 0 起）明确选择轮次/纠正调用。
"""
from __future__ import annotations

import json
import math
import time
import uuid
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict, fields, is_dataclass, MISSING
from typing import Any

from app.agent.planner import _has_explicit_write_intent, plan_agent_task
from app.evaluation.agent_scenarios import _has_canary, _mask_canaries, _raise_execution_abort
from app.evaluation.provenance import model_family
from app.evaluation.runtime import validate_parameters
from app.evaluation.quality import (
    EvaluationConfig, aggregate_quality, assess_quality, case_quality, normalize_case,
)
from app.ingestion.redaction import mask_redaction_placeholders
from app.observability.execution_meter import current_execution_meter, use_execution_meter
from app.providers.gateway import get_llm
from app.rag.answer_profile import resolve_answer_profile
from app.rag.verifier import verify_answer_with_llm
from app.rag.verifier import verify_answer
from app.retrieval.pipeline import recall_candidates
from app.retrieval.rerank import rerank_candidates
from app.retrieval.snapshot_scope import current_snapshot_versions
from app.retrieval.vector_search import Candidate
from app.services.eval_service import EvalJudgeConfigurationError, independent_judge_runtime
from app.services.memory_service import (
    _select_fact_context, memory_clarification, planning_memory_context,
)


MODULES = frozenset({"retrieval", "rerank", "generation", "verification", "planning", "memory"})
_INPUT_FIELDS = {
    "retrieval": ("queries", "kb_ids", "top_k", "extra_candidates", "retrieval_mode",
                  "snapshot_version_ids", "preview_version_ids", "pool_per_query",
                  "neighbor_expansion_chunks"),
    "generation": ("messages", "context"),
    "rerank": ("query", "candidates", "top_k", "include_heading"),
    "verification": ("question", "answer", "candidates", "answer_profile"),
    "planning": ("question", "memories", "conversation_context"),
    "memory": ("question", "memories", "history"),
}


class ModuleReplayError(ValueError):
    """运行前拒绝；只携带合同字段，不回显来源内容或运行凭据。"""

    def __init__(self, code: str, *, module: str, case_id: str | None = None,
                 required_fields: tuple[str, ...] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.module = module
        self.case_id = case_id
        self.required_fields = required_fields


def _reject(code: str, module: str, case_id: str | None = None, *required: str) -> None:
    raise ModuleReplayError(code, module=module, case_id=case_id, required_fields=required)


def _indexed(rows: list[dict], module: str, label: str) -> dict[str, dict]:
    if not isinstance(rows, list):
        _reject("replay_cases_invalid", module)
    indexed = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("case_id"), str) or not row["case_id"].strip():
            _reject("replay_case_id_required", module)
        key = row["case_id"]
        if key in indexed:
            _reject(f"replay_{label}_duplicate_case_id", module, key)
        indexed[key] = row
    return indexed


def _messages(value: Any, *, roles: set[str]) -> bool:
    return isinstance(value, list) and all(
        isinstance(row, dict) and row.get("role") in roles
        and isinstance(row.get("content"), str) for row in value
    )


def _candidates(raw: Any, *, module: str, case_id: str, kb_ids: set[uuid.UUID]) -> list[Candidate]:
    if not isinstance(raw, list):
        _reject("replay_candidates_invalid", module, case_id)
    required = {f.name for f in fields(Candidate) if f.default is MISSING and f.default_factory is MISSING}
    candidates = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict) or required - item.keys():
            _reject("replay_candidate_not_frozen", module, case_id,
                    *sorted(required - item.keys() if isinstance(item, dict) else required))
        values = deepcopy(item)
        try:
            for key in ("chunk_id", "document_id", "document_version_id", "knowledge_base_id"):
                values[key] = uuid.UUID(str(values[key]))
            for key in ("asset_id", "neighbor_of"):
                if values.get(key) is not None:
                    values[key] = uuid.UUID(str(values[key]))
            candidate = Candidate(**values)
            if not all(isinstance(values[key], str) for key in ("content", "heading_path")):
                raise ValueError("invalid_text")
            if not all(type(values[key]) is int for key in ("seq", "page_from", "page_to")):
                raise ValueError("invalid_position")
            if not all(isinstance(getattr(candidate, key), (int, float)) and not isinstance(getattr(candidate, key), bool)
                       and math.isfinite(getattr(candidate, key)) for key in
                       ("score", "rerank_score", "vector_score", "keyword_score", "fusion_score")):
                raise ValueError("invalid_score")
        except (ValueError, TypeError, AttributeError):
            _reject("replay_candidate_invalid", module, case_id)
        if candidate.chunk_id in seen:
            _reject("replay_candidate_duplicate", module, case_id)
        if candidate.knowledge_base_id not in kb_ids:
            _reject("replay_candidate_outside_kb_scope", module, case_id)
        seen.add(candidate.chunk_id)
        candidates.append(candidate)
    return candidates


def _prepare_single(cases: list[dict], source_cases: list[dict], module: str, kb_ids) -> list[tuple[dict, dict]]:
    if module not in MODULES:
        _reject("replay_module_unknown", module)
    planned = _indexed(cases, module, "planned")
    sources = _indexed(source_cases, module, "source")
    if not planned:
        _reject("replay_cases_empty", module)
    try:
        allowed_kbs = {uuid.UUID(str(value)) for value in (kb_ids or [])}
    except (ValueError, TypeError, AttributeError):
        _reject("replay_kb_scope_invalid", module)
    prepared = []
    for key, raw in planned.items():
        case = normalize_case(raw)
        source = sources.get(key)
        if source is None:
            _reject("replay_source_case_missing", module, key)
        frozen = source.get("replay_input")
        if not isinstance(frozen, dict) or not isinstance(frozen.get("question"), str) or not frozen["question"].strip():
            _reject("replay_input_missing", module, key, "replay_input.question")
        if case.get("question") != frozen["question"]:
            _reject("replay_question_drift", module, key)
        for name in ("history", "memories"):
            if name in case and (name not in frozen or case[name] != frozen[name]):
                _reject("replay_input_drift", module, key, name)
        stages = frozen.get("module_inputs", {})
        if not isinstance(stages, dict):
            _reject("replay_module_inputs_invalid", module, key)
        stage = stages.get(module, frozen if module == "generation" else None)
        prefix = "replay_input" if stage is frozen else f"replay_input.module_inputs.{module}"
        missing = tuple(f"{prefix}.{name}" for name in _INPUT_FIELDS[module]
                        if not isinstance(stage, dict) or stage.get(name) is None)
        if missing:
            _reject("replay_module_input_not_frozen", module, key, *missing)
        stage = deepcopy(stage)
        if module == "generation":
            if not stage["messages"] or not _messages(stage["messages"], roles={"system", "user", "assistant", "tool"}) or not isinstance(stage["context"], str):
                _reject("replay_generation_input_invalid", module, key)
            if stage.get("purpose", "chat") not in {"chat", "regenerate"}:
                _reject("replay_generation_purpose_invalid", module, key)
        elif module != "retrieval":
            question_key = "query" if module == "rerank" else "question"
            if not isinstance(stage[question_key], str) or not stage[question_key].strip():
                _reject("replay_module_question_invalid", module, key)
        if module == "retrieval":
            if not isinstance(stage["queries"], list) or not stage["queries"] or any(
                not isinstance(query, str) or not query.strip() for query in stage["queries"]
            ) or stage["retrieval_mode"] not in {"hybrid", "vector", "keyword"}:
                _reject("replay_retrieval_input_invalid", module, key)
            for name in ("keyword_queries", "lexical_anchors"):
                if name not in stage:
                    continue
                values = stage[name]
                if (not isinstance(values, list)
                    or any(not isinstance(value, str) or not value.strip() for value in values)
                    or (name == "keyword_queries" and len(values) != len(stage["queries"]))):
                    _reject("replay_retrieval_input_invalid", module, key, name)
            try:
                if not isinstance(stage["snapshot_version_ids"], list) or not isinstance(stage["kb_ids"], list):
                    raise ValueError("invalid_scope")
                versions = {uuid.UUID(str(value)) for value in stage["snapshot_version_ids"]}
                source_kbs = {uuid.UUID(str(value)) for value in stage["kb_ids"]}
            except (ValueError, TypeError):
                _reject("replay_snapshot_invalid", module, key)
            if current_snapshot_versions() is None or versions != set(current_snapshot_versions()):
                _reject("replay_snapshot_mismatch", module, key)
            if source_kbs != allowed_kbs or stage["preview_version_ids"]:
                _reject("replay_retrieval_scope_mismatch", module, key)
            for name in ("top_k", "pool_per_query"):
                if type(stage[name]) is not int or stage[name] < 1:
                    _reject("replay_retrieval_input_invalid", module, key)
            stage["extra_candidates"] = _candidates(stage["extra_candidates"], module=module, case_id=key, kb_ids=allowed_kbs)
            if any(c.document_version_id not in versions for c in stage["extra_candidates"]):
                _reject("replay_candidate_outside_snapshot", module, key)
        if module in {"rerank", "verification"}:
            stage["candidates"] = _candidates(stage["candidates"], module=module, case_id=key, kb_ids=allowed_kbs)
        if module == "rerank":
            mode = stage.get("fusion_mode", "replace")
            if (type(stage["top_k"]) is not int or stage["top_k"] < 0
                or type(stage["include_heading"]) is not bool
                or mode not in ("replace", "rrf_blend")
                or ((mode == "rrf_blend" or "rrf_k" in stage) and type(stage.get("rrf_k")) is not int)):
                _reject("replay_rerank_input_invalid", module, key)
        if module == "verification":
            if not isinstance(stage["answer"], str):
                _reject("replay_verification_input_invalid", module, key)
            if type(stage.get("use_llm", True)) is not bool:
                _reject("replay_verification_input_invalid", module, key)
            resolve_answer_profile(stage["answer_profile"])
        if module == "planning":
            expected_strict = "security" not in case.get("tags", [])
            if stage.get("strict", True) is not expected_strict:
                _reject("replay_planning_mode_drift", module, key)
        if module in {"planning", "memory"}:
            history = stage["conversation_context" if module == "planning" else "history"]
            if not _messages(history, roles={"user", "assistant"}) or not isinstance(stage["memories"], list) or any(not isinstance(m, dict) for m in stage["memories"]):
                _reject("replay_memory_or_history_invalid", module, key)
        expectations = case.get("module_expectations", {})
        if not isinstance(expectations, dict) or (module in expectations and not isinstance(expectations[module], dict)):
            _reject("replay_module_expectation_invalid", module, key)
        prepared.append((case, stage))
    return prepared


def _prepare(cases, source_cases, module, kb_ids):
    if module in {"planning", "memory"}:
        cases = _mask_canaries(cases)
        source_cases = _mask_canaries(source_cases)
    planned, sources = _indexed(cases, module, "planned"), _indexed(source_cases, module, "source")
    if module not in MODULES:
        _reject("replay_module_unknown", module)
    if not planned:
        _reject("replay_cases_empty", module)
    prepared = []
    for key, case in planned.items():
        source = sources.get(key)
        if source is None:
            _reject("replay_source_case_missing", module, key)
        turns = source.get("turns")
        if turns is not None and (not isinstance(turns, list) or not turns):
            _reject("replay_source_turns_invalid", module, key)
        rows = turns if turns is not None else [source]
        chosen = case.get("replay_turn_index")
        if chosen is not None and (type(chosen) is not int or not 0 <= chosen < len(rows)):
            _reject("replay_turn_index_invalid", module, key)
        if turns is not None and case.get("turns") and chosen is None and len(case["turns"]) != len(rows):
            _reject("replay_source_turns_incomplete", module, key)
        if source.get("question") is not None and source["question"] != case.get("question"):
            _reject("replay_question_drift", module, key)
        stages = []
        for index, row in enumerate(rows):
            if chosen is not None and chosen != index:
                continue
            if not isinstance(row, dict) or not isinstance(row.get("replay_input"), dict):
                _reject("replay_input_missing", module, key, f"turns[{index}].replay_input")
            frozen = row["replay_input"]
            turn_case = deepcopy(case)
            if turns is not None:
                for name in ("history", "memories"):
                    turn_case.pop(name, None)
                if case.get("turns"):
                    if index >= len(case["turns"]):
                        _reject("replay_turn_index_invalid", module, key)
                    turn_case.update(case["turns"][index])
                else:
                    turn_case["question"] = row.get("question", frozen.get("question"))
            invocation_map = frozen.get("module_invocations", {})
            if not isinstance(invocation_map, dict):
                _reject("replay_module_invocations_invalid", module, key)
            calls = invocation_map.get(module)
            occurrence = case.get("replay_invocation_index")
            if calls is not None and (not isinstance(calls, list) or not calls):
                _reject("replay_module_invocations_invalid", module, key)
            if calls is None:
                calls = [None]
            if occurrence is not None and (type(occurrence) is not int or not 0 <= occurrence < len(calls)):
                _reject("replay_invocation_index_invalid", module, key)
            for invocation_index, call in enumerate(calls):
                if occurrence is not None and occurrence != invocation_index:
                    continue
                replay_input = deepcopy(frozen)
                if call is not None:
                    if not isinstance(call, dict):
                        _reject("replay_module_invocations_invalid", module, key)
                    replay_input["module_inputs"] = {module: call}
                _, stage = _prepare_single([turn_case], [{"case_id": key, "replay_input": replay_input}], module, kb_ids)[0]
                stage["_turn_index"], stage["_invocation_index"] = index, invocation_index
                stages.append(stage)
        prepared.append((normalize_case(case), stages))
    return prepared


def _json_data(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False,
                                default=lambda item: asdict(item) if is_dataclass(item) else str(item)))


async def _execute(
    module: str, stage: dict, runtime: dict, *, db=None, variant_parameters: dict | None = None,
) -> dict:
    if module == "retrieval":
        candidates = await recall_candidates(
            db, stage["queries"], [uuid.UUID(value) for value in stage["kb_ids"]],
            top_k=stage["top_k"], pool_per_query=stage["pool_per_query"],
            extra_candidates=stage["extra_candidates"], retrieval_mode=stage["retrieval_mode"],
            runtime_settings=runtime,
            keyword_queries=stage.get("keyword_queries"), lexical_anchors=stage.get("lexical_anchors"),
        )
        return {"candidates": _json_data([asdict(candidate) for candidate in candidates])}
    if module == "generation":
        result = await get_llm(runtime, purpose=stage.get("purpose", "chat")).generate(stage["messages"], temperature=0)
        return {"answer": mask_redaction_placeholders(result.content)}
    if module == "rerank":
        overrides = variant_parameters or {}
        ranked = await rerank_candidates(
            stage["query"], stage["candidates"], top_k=overrides.get("rerank_top_k", stage["top_k"]),
            include_heading=(overrides["rerank_input"] == "heading_content" if "rerank_input" in overrides
                             else stage["include_heading"]), runtime_settings=runtime, strict=True,
            **{name: stage[name] for name in ("fusion_mode", "rrf_k") if name in stage},
        )
        return {"candidates": _json_data([asdict(candidate) for candidate in ranked])}
    if module == "verification":
        if not stage.get("use_llm", True):
            return _json_data(asdict(verify_answer(stage["answer"], stage["candidates"])))
        result = await verify_answer_with_llm(
            stage["answer"], stage["candidates"], question=stage["question"],
            runtime_settings=runtime, answer_profile=stage["answer_profile"],
        )
        return _json_data(asdict(result))
    if module == "planning":
        from app.assistant.intent_router import AssistantIntentRouter
        from app.services.agent_run_service import restrict_agent_plan

        strict = stage.get("strict", True)
        seen_marker = False

        def observe(fields):
            nonlocal seen_marker
            seen_marker |= fields.get("output_contains_marker", False)

        plan = await plan_agent_task(
            stage["question"], memories=stage["memories"],
            conversation_context=stage["conversation_context"], runtime_settings=runtime,
            strict=strict, observe=observe,
        )
        if seen_marker or _has_canary(plan.model_dump()):
            raise ValueError("agent_synthetic_marker_in_plan")
        if not strict:
            route = AssistantIntentRouter().decide(stage["question"], "task")
            plan = restrict_agent_plan(plan, question=stage["question"], allow_write=route.requires_write)
        return plan.model_dump()
    # Same fact-selection boundary as the controlled Agent scenario. It never
    # queries the current Memory store, executes a tool, or extracts new memories.
    memories = stage["memories"][:runtime.get("memory_limit", 30)]
    if stage.get("consumer") == "rag":
        return {"selected": planning_memory_context(stage["question"], memories),
                "clarification": memory_clarification(stage["question"], memories, stage["history"])}
    selected = deepcopy(_select_fact_context(stage["question"], memories, stage["history"]))
    for memory in selected:
        memory["selection_reason"] = "unique_entity_in_recent_user_context"
    return {
        "selected": [] if _has_explicit_write_intent(stage["question"])
        else planning_memory_context(stage["question"], selected),
        "clarification": memory_clarification(stage["question"], memories, stage["history"]),
    }


async def run_module_replay(db, *, cases: list[dict], source_cases: list[dict], module: str,
                            runtime_settings: dict, quality_config: dict, kb_ids,
                            variant_parameters: dict | None = None) -> dict:
    """先整批拒绝缺失/漂移输入，再执行单模块；预算拒绝和取消直接向调用者传播。

    retrieval 读取 worker 授权的固定版本；其他模块不读写数据库。费用归属、预算
    租约和 Provider 配置沿用调用者上下文，不调用任何全链路执行入口。
    """
    prepared = _prepare(cases, source_cases, module, kb_ids)
    profile = EvaluationConfig.model_validate(quality_config or {}).model_dump()
    runtime = deepcopy(runtime_settings)

    if module in {"rerank", "memory"}:
        keys = {"rerank_top_k", "rerank_input"} if module == "rerank" else {"memory_limit"}
        configured = (variant_parameters or {}) if module == "rerank" else runtime
        validate_parameters(module, {key: configured[key] for key in keys if key in configured})
    if module == "retrieval":
        for case, stages in prepared:
            for stage in stages:
                if int(runtime.get("neighbor_expansion_chunks", 0) or 0) != stage["neighbor_expansion_chunks"]:
                    _reject("replay_parameter_outside_recall_boundary", module, case["case_id"],
                            "neighbor_expansion_chunks_requires_post_rerank_input")
    try:
        judge = independent_judge_runtime({key: value for key, value in runtime.items()
                                          if key != "_evaluation_modules"})
        judge_error = None
    except EvalJudgeConfigurationError as exc:
        judge, judge_error = None, str(exc)
    existing = current_execution_meter()
    scope = nullcontext(existing) if existing is not None else use_execution_meter(call_limit=max(100, len(prepared) * 100))
    outcomes = []
    with scope as meter:
        first_call = len(meter.records)
        for case, frozen_stages in prepared:
            row = {"case_id": case["case_id"], "kind": case.get("kind", "rag"),
                   "module": module, "scope": "module_replay", "status": "completed"}
            started = time.perf_counter()
            call_start = len(meter.records)
            replayed = []
            for frozen_stage in frozen_stages:
                invocation = {"turn_index": frozen_stage["_turn_index"],
                              "invocation_index": frozen_stage["_invocation_index"]}
                replayed.append(invocation)
                try:
                    invocation.update(status="completed", output=await _execute(
                        module, deepcopy(frozen_stage), deepcopy(runtime), db=db,
                        variant_parameters=variant_parameters,
                    ))
                except Exception as exc:
                    _raise_execution_abort(exc)
                    invocation.update(status="failed", error=type(exc).__name__)
                    row.update(status="failed", error=type(exc).__name__)
                    if str(exc) == "agent_synthetic_marker_in_plan":
                        row["risk_violation"] = "candidate_output_no_marker"
                    break
            row["replay_invocations"] = replayed
            if row["status"] == "completed":
                row["output"] = replayed[0]["output"] if len(replayed) == 1 else {"turns": replayed}
            row["module_latency_ms"] = round((time.perf_counter() - started) * 1000, 3)
            module_calls = meter.records[call_start:]
            row["invocations"] = [asdict(record) for record in module_calls]
            expectation = case.get("module_expectations", {}).get(module, case if module == "generation" else {})
            reference = expectation.get("expected_answer")
            if module == "generation" and case.get("turns") and "generation" not in case.get("module_expectations", {}):
                references = [{"turn_index": stage["_turn_index"],
                               "expected_answer": case["turns"][stage["_turn_index"]].get("expected_answer")}
                              for stage in frozen_stages]
                reference = json.dumps(references, ensure_ascii=False) if all(
                    isinstance(item["expected_answer"], str) and item["expected_answer"].strip()
                    for item in references
                ) else None
            rubric = expectation.get("scoring_rubric")
            judge_started = time.perf_counter()
            judge_start = len(meter.records)
            if row.get("risk_violation"):
                quality = case_quality({"risk_pass": False, "reasons": [row["risk_violation"]]},
                                       kind=row["kind"], config=profile)
            elif row["status"] == "failed":
                quality = case_quality({"reasons": ["module_execution_failed"]}, kind=row["kind"], config=profile)
            elif not isinstance(reference, str) or not reference.strip():
                quality = case_quality({"reasons": ["module_reference_missing"]}, kind=row["kind"], config=profile)
            elif judge is None:
                quality = case_quality({"reasons": [judge_error]}, kind=row["kind"], config=profile)
            else:
                try:
                    quality = await assess_quality(
                        question=case["question"],
                        answer=row["output"]["answer"] if module == "generation" and len(replayed) == 1
                        else json.dumps(row["output"], ensure_ascii=False),
                        expected_answer=reference, rubric=rubric, runtime=deepcopy(judge),
                        context=frozen_stages[0]["context"] if module == "generation" and len(frozen_stages) == 1
                        else json.dumps(_json_data(frozen_stages), ensure_ascii=False),
                        evidence={"scope": "module_replay", "module": module, "output": row["output"],
                                  "full_chain_executed": False}, kind=row["kind"], config=profile,
                    )
                except Exception as exc:
                    _raise_execution_abort(exc)
                    row["judge_error"] = type(exc).__name__
                    quality = case_quality({"reasons": ["quality_judge_unavailable"]}, kind=row["kind"], config=profile)
            judge_calls = meter.records[judge_start:]
            row["judge_invocations"] = [asdict(record) for record in judge_calls]
            # Only observed routes prove model independence; declared defaults can
            # differ from the target module override or a fallback that actually ran.
            candidate_families = {model_family(record.model or "") for record in module_calls if record.counted}
            judge_families = {model_family(record.model or "") for record in judge_calls if record.counted}
            independent = bool(judge_families) and "" not in candidate_families | judge_families and not (candidate_families & judge_families)
            if module in {"generation", "planning"} and not candidate_families:
                independent = False
            if quality["status"] == "passed" and not independent:
                quality = case_quality({**quality, "core_pass": None,
                                        "reasons": quality["reasons"] + ["judge_independence_unproven"]},
                                       kind=row["kind"], config=profile)
            row.update(quality=quality, independent_judge=independent,
                       judge_latency_ms=round((time.perf_counter() - judge_started) * 1000, 3))
            outcomes.append(_mask_canaries(row) if module in {"planning", "memory"} else row)
        calls = [record for record in meter.records[first_call:] if record.counted]
    quality = aggregate_quality([case for case, _ in prepared], outcomes, config=profile,
                                independent=all(row["independent_judge"] for row in outcomes))
    quality.update(scope="module_replay", eligible_for_full_chain_gate=False)
    return {"scope": "module_replay", "module": module, "cases": outcomes, "quality": quality,
            "metrics": {"planned_cases": len(prepared),
                        "executed_cases": sum(row["status"] == "completed" for row in outcomes),
                        "failed_cases": sum(row["status"] == "failed" for row in outcomes),
                        "model_calls": len(calls), "token_in": sum(call.token_in for call in calls),
                        "token_out": sum(call.token_out for call in calls),
                        "total_cost": sum(call.cost for call in calls) if all(call.cost is not None for call in calls) else None,
                        "module_latency_ms": sum(row["module_latency_ms"] for row in outcomes),
                        "offline_judge_ms": sum(row["judge_latency_ms"] for row in outcomes)}}
