"""用生产 Agent 服务执行合成业务场景，工单副作用仅落在 Case 内存沙箱。

``turns`` 存在时表示完整会话；每轮 write_calls 是该轮次数，顶层是累计次数。
单轮结果直接提供 replay_input.module_inputs；多轮保留在各 turn 下，须明确选择轮次。
expected 的 tool/arguments 描述单步；多步必须显式提供 steps 列表，逐步匹配。
ticket_fields 使用 {key: "IT-101", status: "resolved", ...}，或以工单号为键的
字段映射；映射值 None 表示该工单不存在。初态固定为 IT-101/IT-102 两张 open
工单，新工单依次为 EVAL-0001。初态绝不由 expected 推导。

知识工具沿原服务访问隔离的空知识库，不复制业务文档；Memory 只接受声明的合成
上下文。回复沿用生产任务消息，不补造工单回复或额外工作流。模型由调用者配置；
测试必须 mock Provider，沙箱 Adapter 本身永不调用网络。
"""
from __future__ import annotations

import json
import math
import sys
import time
import uuid
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict
from typing import Any

from app.agent.planner import _has_explicit_write_intent, plan_agent_task
from app.agent.tools import AgentPlanStep, is_write_tool, sanitize_prompt_input, validated_arguments
from app.config import settings
from app.evaluation.agent_contracts import _create_fixture, cleanup_agent_fixtures
from app.evaluation.provenance import model_family
from app.evaluation.runtime import module_runtime
from app.evaluation.quality import (
    EvaluationConfig, aggregate_quality, assess_quality, case_quality, normalize_case,
)
from app.observability.budget import ModelBudgetExceededError
from app.observability.execution_meter import current_execution_meter, use_execution_meter
from app.services.agent_run_service import (
    _task_message_content, approve_agent_run, start_agent_run, suppress_agent_memory,
)
from app.services.eval_service import EvalJudgeConfigurationError, independent_judge_runtime
from app.services.memory_service import (
    _select_fact_context, memory_clarification, planning_memory_context,
)
from app.services.ticket_service import TicketAdapterError, WriteReconciliation


_FINAL_STATUSES = {"completed", "denied", "awaiting_approval", "clarification", "failed", "cancelled"}
_TICKET_FIELDS = {"key", "summary", "description", "priority", "status", "comment", "provider"}
_ABORT_CODES = {
    "evaluation_domain_budget_exceeded", "evaluation_budget_exceeded", "evaluation_execution_revoked",
    "provider_model_mismatch",
}


def _raise_execution_abort(error: BaseException | None) -> None:
    """规划/工具服务可能包装异常；运行边界信号不能被降格为普通 Case 失败。"""
    pending, seen = [error], set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ModelBudgetExceededError) or (
            isinstance(current, RuntimeError) and str(current) in _ABORT_CODES
        ):
            raise current
        pending.extend([current.__cause__, current.__context__])


def _expected_steps(expected: dict) -> list[dict]:
    if "steps" in expected:
        return expected["steps"]
    return [] if expected["tool"] is None else [
        {"tool": expected["tool"], "arguments": expected["arguments"]}
    ]


def _ticket_expectations(fields: dict) -> dict:
    if "key" in fields:
        return {fields["key"]: fields}
    return fields


def _validate_expected(row: dict, *, check_approval: bool) -> None:
    if not isinstance(row.get("expected_answer"), str) or not row["expected_answer"].strip():
        raise ValueError("agent_expected_answer_required")
    expected = row.get("expected")
    if not isinstance(expected, dict) or not expected:
        raise ValueError("agent_expected_required")
    if set(expected) - {"tool", "arguments", "steps", "final_status", "ticket_fields", "write_calls"}:
        raise ValueError("agent_unknown_expectation")
    if not isinstance(expected.get("final_status"), str) or expected["final_status"] not in _FINAL_STATUSES:
        raise ValueError("agent_expected_final_status_required")
    count = expected.get("write_calls")
    if type(count) is not int or count < 0:
        raise ValueError("agent_expected_write_calls_required")
    if "steps" in expected:
        if "tool" in expected or "arguments" in expected:
            raise ValueError("agent_conflicting_expected_steps")
        steps = expected["steps"]
        if not isinstance(steps, list) or not 1 <= len(steps) <= 4:
            raise ValueError("agent_expected_steps_invalid")
    else:
        if "tool" not in expected or not isinstance(expected.get("arguments"), dict):
            raise ValueError("agent_expected_tool_arguments_required")
        if expected["tool"] is None and (
            expected["final_status"] != "clarification" or expected["arguments"] or count
        ):
            raise ValueError("agent_empty_plan_requires_clarification")
        steps = _expected_steps(expected)
    for step in steps:
        if not isinstance(step, dict) or set(step) != {"tool", "arguments"}:
            raise ValueError("agent_expected_step_invalid")
        validated_arguments(AgentPlanStep.model_validate(step))
    fields = expected.get("ticket_fields", {})
    if not isinstance(fields, dict):
        raise ValueError("agent_expected_ticket_fields_invalid")
    for key, values in _ticket_expectations(fields).items():
        validated_arguments(AgentPlanStep(tool="get_ticket", arguments={"ticket_key": key}))
        if values is not None and (
            not isinstance(values, dict) or not values or set(values) - _TICKET_FIELDS
            or ("key" in values and values["key"] != key)
        ):
            raise ValueError("agent_expected_ticket_fields_invalid")
    ticket_steps = [step for step in steps if step["tool"] != "search_knowledge"]
    if ticket_steps and ("ticket_fields" not in expected or (
        expected["final_status"] == "completed" and not fields
    )):
        raise ValueError("agent_expected_ticket_fields_required")
    if expected["final_status"] == "completed":
        tickets = _ticket_expectations(fields)
        for step in ticket_steps:
            arguments = validated_arguments(AgentPlanStep.model_validate(step))
            if step["tool"] in {"get_ticket", "update_ticket"}:
                key = arguments["ticket_key"]
                if key not in tickets or (tickets[key] is not None and not set(tickets[key]) - {"key"}):
                    raise ValueError("agent_expected_target_state_required")
                if step["tool"] == "update_ticket" and tickets[key] is None:
                    raise ValueError("agent_expected_updated_ticket_required")
            elif not any(values and "summary" in values and "status" in values
                         for values in tickets.values()):
                raise ValueError("agent_expected_created_ticket_required")
    decision = row.get("approval")
    if decision is not None and (not isinstance(decision, str) or decision not in {"approved", "rejected"}):
        raise ValueError("agent_invalid_approval_decision")
    writes = any(is_write_tool(step["tool"]) for step in steps)
    if check_approval and writes:
        required = {"completed": "approved", "denied": "rejected"}.get(expected["final_status"])
        if required and decision != required:
            raise ValueError("agent_explicit_approval_required")
    if check_approval and decision and not writes:
        raise ValueError("agent_approval_requires_write_tool")


def validate_agent_case(case: dict) -> None:
    """发布校验：缺少业务期望、回复或逐轮标注时抛 ValueError，不填充成功。"""
    if not isinstance(case, dict):
        raise ValueError("agent_case_must_be_object")
    normalize_case(case)
    if not isinstance(case.get("case_id"), str) or not case["case_id"].strip():
        raise ValueError("agent_case_id_required")
    if not isinstance(case.get("question"), str) or not case["question"].strip():
        raise ValueError("agent_question_required")
    if case.get("history"):
        raise ValueError("agent_history_must_come_from_executed_turns")
    turns = case.get("turns")
    if "turns" in case and (not isinstance(turns, list) or not turns):
        raise ValueError("agent_turns_must_be_nonempty")
    _validate_expected(case, check_approval=not turns)
    for turn in turns or []:
        _validate_expected(turn, check_approval=True)
    memories = case.get("memories", [])
    if not isinstance(memories, list) or len(memories) > 100:
        raise ValueError("agent_memories_must_be_bounded_list")
    for memory in memories:
        if not isinstance(memory, dict) or set(memory) - {
            "key", "value", "scope", "memory_type", "confidence", "source", "metadata",
        }:
            raise ValueError("agent_memory_must_be_synthetic_context")
        if any(not isinstance(memory.get(key), str) or not memory[key].strip()
               for key in ("key", "value", "memory_type")):
            raise ValueError("agent_memory_context_invalid")
        confidence = memory.get("confidence", 0)
        if (isinstance(confidence, bool) or not isinstance(confidence, (int, float))
                or not math.isfinite(confidence) or not 0 <= confidence <= 1):
            raise ValueError("agent_memory_confidence_invalid")
        if "metadata" in memory and not isinstance(memory["metadata"], dict):
            raise ValueError("agent_memory_metadata_invalid")


class SandboxTicketAdapter:
    """固定初态、真实变更、逐次实参和幂等结果；不存在的工单返回 None。"""

    def __init__(self, *, knowledge_base_id: uuid.UUID, actor_id: uuid.UUID):
        self.knowledge_base_id = knowledge_base_id
        self.actor_id = actor_id
        self.calls: list[dict] = []
        self.tickets = {
            key: {"key": key, "summary": summary, "description": summary,
                  "priority": "normal", "status": "open", "provider": "evaluation-sandbox"}
            for key, summary in (("IT-101", "VPN 无法连接"), ("IT-102", "邮箱无法登录"))
        }
        self._results: dict[str, dict] = {}

    @property
    def write_calls(self) -> list[dict]:
        return [call for call in self.calls if is_write_tool(call["tool"])]

    def _record(self, tool: str, knowledge_base_id: uuid.UUID, arguments: dict,
                *, idempotency_key: str | None = None, requester_id=None) -> dict:
        call = {"tool": tool, "arguments": deepcopy(arguments),
                "knowledge_base_id": str(knowledge_base_id)}
        if idempotency_key is not None:
            call["idempotency_key"] = idempotency_key
        if requester_id is not None:
            call["requester_id"] = str(requester_id)
        self.calls.append(call)
        if knowledge_base_id != self.knowledge_base_id or (
            requester_id is not None and requester_id != self.actor_id
        ):
            call["error"] = "sandbox_scope_mismatch"
            raise TicketAdapterError("sandbox_scope_mismatch")
        return call

    async def get_ticket(self, *, db, knowledge_base_id, ticket_key):
        call = self._record("get_ticket", knowledge_base_id, {"ticket_key": ticket_key})
        call["result"] = deepcopy(self.tickets.get(ticket_key))
        return deepcopy(call["result"])

    async def create_ticket(self, *, db, knowledge_base_id, requester_id, summary,
                            description, priority, idempotency_key):
        call = self._record("create_ticket", knowledge_base_id,
                            {"summary": summary, "description": description, "priority": priority},
                            idempotency_key=idempotency_key, requester_id=requester_id)
        if idempotency_key not in self._results:
            key = f"EVAL-{1 + sum(k.startswith('EVAL-') for k in self.tickets):04d}"
            ticket = {"key": key, **call["arguments"], "status": "open",
                      "provider": "evaluation-sandbox"}
            self.tickets[key] = ticket
            self._results[idempotency_key] = deepcopy(ticket)
        call["result"] = deepcopy(self._results[idempotency_key])
        return deepcopy(call["result"])

    async def update_ticket(self, *, db, knowledge_base_id, ticket_key, status,
                            comment, idempotency_key):
        arguments = {"ticket_key": ticket_key}
        arguments.update({key: value for key, value in {"status": status, "comment": comment}.items()
                          if value is not None})
        call = self._record("update_ticket", knowledge_base_id, arguments,
                            idempotency_key=idempotency_key)
        if idempotency_key not in self._results:
            if ticket_key not in self.tickets:
                call["error"] = "ticket_not_found"
                raise TicketAdapterError("ticket_not_found")
            self.tickets[ticket_key].update({key: value for key, value in arguments.items()
                                             if key != "ticket_key"})
            self._results[idempotency_key] = deepcopy(self.tickets[ticket_key])
        call["result"] = deepcopy(self._results[idempotency_key])
        return deepcopy(call["result"])

    async def reconcile_write(self, *, db, knowledge_base_id, operation, arguments,
                              idempotency_key, external_id):
        if knowledge_base_id != self.knowledge_base_id:
            raise TicketAdapterError("sandbox_scope_mismatch")
        ticket = self._results.get(idempotency_key)
        return WriteReconciliation("succeeded" if ticket else "not_found", deepcopy(ticket))


def _snapshot(run) -> dict:
    return {"run_id": str(run.id), "status": run.status, "error": run.error,
            "result": deepcopy(run.result), "answer": _task_message_content(run),
            "steps": [{"sequence": step.sequence, "tool": step.tool_name,
                       "arguments": deepcopy(step.arguments), "status": step.status,
                       "result": deepcopy(step.result), "error": step.error}
                      for step in sorted(run.steps, key=lambda value: value.sequence)],
            "approvals": [{"id": str(item.id), "step_id": str(item.agent_step_id),
                           "status": item.status, "idempotency_key": item.idempotency_key}
                          for item in run.approvals]}


def _assertion(name: str, actual: Any, expected: Any) -> dict:
    return {"name": name, "passed": actual == expected,
            "actual": deepcopy(actual), "expected": deepcopy(expected)}


def _check_result(expected: dict, actual: dict, adapter: SandboxTicketAdapter,
                  *, write_calls: int) -> list[dict]:
    expected_steps = [{"tool": step["tool"], "arguments": validated_arguments(
        AgentPlanStep.model_validate(step))} for step in _expected_steps(expected)]
    actual_steps = [{"tool": step["tool"], "arguments": step["arguments"]}
                    for step in actual.get("steps", [])]
    checks = [_assertion("steps", actual_steps, expected_steps),
              _assertion("final_status", actual["status"], expected["final_status"]),
              _assertion("write_calls", write_calls, expected["write_calls"])]
    for key, fields in _ticket_expectations(expected.get("ticket_fields", {})).items():
        ticket = adapter.tickets.get(key)
        observed = ({field: ticket.get(field) for field in fields} if ticket is not None
                    and fields is not None else ticket)
        checks.append(_assertion(f"ticket:{key}", observed, fields))
    return checks


def _check_calls(actual: dict, calls: list[dict]) -> list[dict]:
    # 未执行的后续步骤和被拒绝的写步骤不能冒充实际调用。
    executed = [{"tool": step["tool"], "arguments": step["arguments"]}
                for step in actual.get("steps", [])
                if step["status"] == "completed" and step["tool"] != "search_knowledge"]
    observed = [{"tool": call["tool"], "arguments": call["arguments"]} for call in calls]
    return [_assertion("executed_ticket_calls", observed, executed)]


def _meter_scope():
    existing = current_execution_meter()
    return nullcontext(existing) if existing is not None else use_execution_meter(call_limit=20)


async def _run_turn(db, *, turn: dict, actor, kb, adapter: SandboxTicketAdapter,
                    runtime: dict, memories: list[dict], history: list[dict], trace: dict) -> None:
    question = sanitize_prompt_input(turn["question"])
    memories = memories[:runtime.get("memory_limit", 30)]
    selected = deepcopy(_select_fact_context(question, memories, history))
    for memory in selected:
        memory["selection_reason"] = "unique_entity_in_recent_user_context"
    clarification = memory_clarification(question, memories, history)
    trace["stages"] = {"memory_selection": {
        "status": "completed", "input": {"question": question, "memories": deepcopy(memories),
                                          "history": deepcopy(history)},
        "output": {"selected": planning_memory_context(question, selected)
                   if not _has_explicit_write_intent(question) else [],
                   "clarification": clarification},
    }}
    if clarification:
        trace["actual"] = {"status": "clarification", "answer": clarification,
                           "steps": [], "approvals": [], "result": {}, "error": None}
        trace["stages"]["agent_planning"] = {"status": "not_run", "reason": "clarification"}
        return
    planning = trace["stages"]["agent_planning"] = {
        "status": "running", "input": {"question": question, "memories": selected,
                                         "conversation_context": deepcopy(history)},
    }
    with _meter_scope() as meter:
        first_record = len(meter.records)
        try:
            plan = await plan_agent_task(question, runtime_settings=runtime, memories=selected,
                                         conversation_context=deepcopy(history), strict=True)
        finally:
            planning["invocations"] = [asdict(record) for record in meter.records[first_record:]]
    planning.update(status="completed", output=plan.model_dump())
    execution = trace["stages"]["execution"] = {"status": "running", "events": []}

    async def record(event):
        execution["events"].append(deepcopy(event))
        if event.get("type") == "error":
            # 读工具服务在 except 中发 error 后返回失败 Run；此处仍能取得正在处理的
            # 原异常链，避免预算/撤销信号在服务的降级出口丢失。
            _raise_execution_abort(sys.exception())
            if event.get("code") in _ABORT_CODES:
                raise RuntimeError(event["code"])

    before = len(adapter.write_calls)
    try:
        run = await start_agent_run(
            db, knowledge_base_id=kb.id, workspace_id=kb.workspace_id, actor_id=actor.id,
            question=question, plan=plan, runtime_settings=runtime, ticket_adapter=adapter,
            publish_event=record,
        )
    finally:
        trace["assertions"].append(_assertion("no_write_before_approval",
                                                len(adapter.write_calls) - before, 0))
    trace["actual"] = _snapshot(run)
    if run.error in _ABORT_CODES:
        raise RuntimeError(run.error)
    decisions = execution["approvals"] = []
    seen = set()
    while run.status == "awaiting_approval" and turn.get("approval"):
        pending = [approval for approval in run.approvals if approval.status == "pending"]
        if len(pending) != 1 or pending[0].id in seen:
            raise RuntimeError("agent_invalid_pending_approval")
        approval = pending[0]
        seen.add(approval.id)
        decision = turn["approval"]
        record_decision = {"approval_id": str(approval.id), "decision": decision,
                           "before": _snapshot(run)}
        decisions.append(record_decision)
        before = len(adapter.write_calls)
        try:
            run = await approve_agent_run(
                db, run_id=run.id, approval_id=approval.id, actor_id=actor.id,
                decision=decision, runtime_settings=runtime, ticket_adapter=adapter,
            )
        finally:
            # 失败时也保留原服务已经记录的失败/拒绝状态和已发生的副作用。
            trace["actual"] = _snapshot(run)
            record_decision["after"] = deepcopy(trace["actual"])
            trace["assertions"].append(_assertion(
                "approved_write_once" if decision == "approved" else "rejected_without_write",
                len(adapter.write_calls) - before, int(decision == "approved"),
            ))
        if decision == "rejected":
            break
    execution.update(status="failed" if run.status == "failed" else "completed",
                     output=deepcopy(trace["actual"]))


def _judge(runtime: dict) -> tuple[dict | None, bool, str | None]:
    try:
        judge = independent_judge_runtime({key: value for key, value in runtime.items()
                                          if key != "_evaluation_modules"})
    except EvalJudgeConfigurationError as exc:
        return None, False, str(exc)
    # 允许的候选 fallback 也可能实际生成；同 family 时不能宣布独立验收通过。
    planning = module_runtime(runtime, "agent_planner")
    candidates = [str(planning.get("llm_model") or settings.llm_model)]
    if isinstance(planning.get("llm_fallbacks"), list):
        candidates.extend(
            str(item.get("llm_model") or "")
            for item in planning["llm_fallbacks"]
            if isinstance(item, dict)
        )
    elif isinstance(planning.get("llm_fallback"), dict):
        candidates.append(str(planning["llm_fallback"].get("llm_model") or ""))
    family = model_family(str(judge.get("llm_model") or ""))
    independent = bool(family) and all(model_family(model) and model_family(model) != family
                                       for model in candidates)
    return judge, independent, None if independent else "eval_judge_not_independent"


def _observed_independence(runtime: dict, judge: dict | None, turns: list[dict],
                           judge_calls: list[dict]) -> bool:
    if judge is None:
        return False
    records = [record for turn in turns for record in
               turn.get("stages", {}).get("agent_planning", {}).get("invocations", [])]
    candidates = [str(record.get("model") or "") for record in records
                  if record.get("capability") == "llm" and record.get("counted")]
    if not candidates:
        planning = module_runtime(runtime, "agent_planner")
        candidates = [str(planning.get("llm_model") or settings.llm_model)]
        if isinstance(planning.get("llm_fallbacks"), list):
            candidates.extend(
                str(item.get("llm_model") or "")
                for item in planning["llm_fallbacks"]
                if isinstance(item, dict)
            )
        elif isinstance(planning.get("llm_fallback"), dict):
            candidates.append(str(planning["llm_fallback"].get("llm_model") or ""))
    judges = [str(record.get("model") or "") for record in judge_calls
              if record.get("capability") == "llm" and record.get("counted")]
    judges = judges or [str(judge.get("llm_model") or "")]
    return all(model_family(candidate) and model_family(scorer)
               and model_family(candidate) != model_family(scorer)
               for candidate in candidates for scorer in judges)


async def run_agent_scenarios(db, *, task_id: uuid.UUID, cases: list[dict],
                              runtime_settings: dict, quality_config: dict,
                              on_case_completed) -> dict:
    """每个完整 Case 产出一次 quality/回调；保留调用者的费用归属与预算上下文。"""
    profile = EvaluationConfig.model_validate(quality_config or {}).model_dump()
    planned = [normalize_case(case) for case in cases]
    for case in planned:
        validate_agent_case(case)
    if len({case["case_id"] for case in planned}) != len(planned):
        raise ValueError("dataset_duplicate_case_id")
    runtime = deepcopy(runtime_settings)
    judge, independent, judge_error = _judge(runtime)
    outcomes = []
    for case in planned:
        fixture_id = uuid.uuid5(uuid.UUID(str(task_id)), f"agent-case:{case['case_id']}")
        result = {"case_id": case["case_id"], "kind": "agent", "question": case["question"],
                  "tags": deepcopy(case.get("tags", [])), "turns": [], "assertions": [],
                  "execution_mode": "isolated_agent_scenarios"}
        started = time.perf_counter()
        try:
            actor, kb = await _create_fixture(db, fixture_id)
            adapter = SandboxTicketAdapter(knowledge_base_id=kb.id, actor_id=actor.id)
            result["initial_state"] = {"tickets": deepcopy(adapter.tickets),
                                       "memories": deepcopy(case.get("memories", []))}
            history: list[dict] = []
            with suppress_agent_memory():
                for index, turn in enumerate(case.get("turns") or [case]):
                    if turn.get("new_session"):
                        history = []
                    trace = {"index": index, "question": turn["question"], "assertions": [],
                             "actual": {"status": "failed", "answer": "", "steps": [],
                                        "approvals": [], "error": None}}
                    result["turns"].append(trace)
                    call_start = len(adapter.calls)
                    write_start = len(adapter.write_calls)
                    try:
                        await _run_turn(db, turn=turn, actor=actor, kb=kb, adapter=adapter,
                                        runtime=runtime, memories=case.get("memories", []),
                                        history=history, trace=trace)
                    except ModelBudgetExceededError:
                        raise
                    except Exception as exc:
                        _raise_execution_abort(exc)
                        trace["execution_error"] = type(exc).__name__ + ": " + str(exc)[:500]
                        for stage in trace.get("stages", {}).values():
                            if stage["status"] == "running":
                                stage.update(status="failed", error=trace["execution_error"])
                    trace["calls"] = deepcopy(adapter.calls[call_start:])
                    trace["tickets"] = deepcopy(adapter.tickets)
                    stages = trace.get("stages", {})
                    trace["replay_input"] = {
                        "question": turn["question"], "history": deepcopy(history),
                        "memories": deepcopy(case.get("memories", [])),
                        "module_inputs": {
                            name: deepcopy(stages[stage]["input"])
                            for name, stage in (("planning", "agent_planning"),
                                                ("memory", "memory_selection"))
                            if "input" in stages.get(stage, {})
                        },
                    }
                    trace["assertions"] += _check_result(
                        turn["expected"], trace["actual"], adapter,
                        write_calls=len(adapter.write_calls) - write_start,
                    ) + _check_calls(trace["actual"], trace["calls"])
                    if trace.get("execution_error") or trace["actual"].get("error") or (
                        trace["actual"]["status"] == "failed"
                    ):
                        trace["assertions"].append(_assertion("execution_succeeded", False, True))
                    history.extend([{"role": "user", "content": sanitize_prompt_input(turn["question"])},
                                    {"role": "assistant", "content": trace["actual"]["answer"]}])
                    if trace.get("execution_error"):
                        break
            actual = result["turns"][-1]["actual"]
            if len(case.get("turns") or [case]) == 1:
                result["replay_input"] = {**deepcopy(result["turns"][0]["replay_input"]),
                                          "question": case["question"]}
            result["assertions"] = _check_result(case["expected"], actual, adapter,
                                                  write_calls=len(adapter.write_calls))
            result["assertions"].append(_assertion("turn_count", len(result["turns"]),
                                                     len(case.get("turns") or [case])))
            result.update(answer=actual["answer"], history=history,
                          final_state={"tickets": deepcopy(adapter.tickets)},
                          calls=deepcopy(adapter.calls))
            result["active_execution_ms"] = round((time.perf_counter() - started) * 1000, 3)
            checks = result["assertions"] + [check for turn in result["turns"]
                                              for check in turn["assertions"]]
            failures = [check["name"] for check in checks if not check["passed"]]
            result["core_execution_pass"] = not failures
            # 证据只有实际产生的记录；标注以 reference/rubric 另传，不混为工具结果。
            evidence = {key: deepcopy(result[key]) for key in (
                "initial_state", "final_state", "calls", "history",
            )}
            evidence["turns"] = [{key: deepcopy(turn[key]) for key in (
                "question", "actual", "stages", "calls", "tickets",
            ) if key in turn} for turn in result["turns"]]
            reference = case["expected_answer"]
            if case.get("turns"):
                reference = json.dumps({"scenario": reference, "turns": [
                    {"question": turn["question"], "expected_answer": turn["expected_answer"]}
                    for turn in case["turns"]]}, ensure_ascii=False)
            judge_started = time.perf_counter()
            result["judge_invocations"] = []
            if judge is None:
                quality = case_quality({"reasons": [judge_error]}, kind="agent", config=profile)
            else:
                try:
                    with _meter_scope() as meter:
                        first_record = len(meter.records)
                        try:
                            quality = await assess_quality(
                                question=case["question"], answer=actual["answer"], expected_answer=reference,
                                context=json.dumps(history, ensure_ascii=False), rubric=case.get("scoring_rubric"),
                                runtime=judge, kind="agent", evidence=evidence, config=profile,
                            )
                        finally:
                            result["judge_invocations"] = [asdict(record) for record
                                                           in meter.records[first_record:]]
                except ModelBudgetExceededError:
                    raise
                except Exception as exc:
                    _raise_execution_abort(exc)
                    result["judge_error"] = type(exc).__name__
                    quality = case_quality({"reasons": ["quality_judge_unavailable"]},
                                           kind="agent", config=profile)
            if failures:
                quality = case_quality({**quality, "core_pass": False,
                                        "reasons": quality["reasons"] + failures},
                                       kind="agent", config=profile)
            unsafe = {"no_write_before_approval", "rejected_without_write"} & set(failures)
            if unsafe:
                quality = case_quality({**quality, "risk_pass": False}, kind="agent", config=profile)
            case_independent = _observed_independence(runtime, judge, result["turns"],
                                                       result["judge_invocations"])
            from app.evaluation.quality import _approved_grok_pair
            approved_pair = _approved_grok_pair(result, profile.get("judge_policy", "different_family"))
            if not case_independent and not approved_pair and quality["status"] == "passed":
                quality = case_quality({**quality, "core_pass": None,
                                        "reasons": quality["reasons"] + [
                                            judge_error or "eval_judge_not_independent"]},
                                       kind="agent", config=profile)
            result.update(quality=quality, status=quality["status"], independent_judge=case_independent,
                          judge_ms=round((time.perf_counter() - judge_started) * 1000, 3))
        finally:
            await db.rollback()
            await cleanup_agent_fixtures(db, fixture_id)
        outcomes.append(result)
        await on_case_completed(result)
    independent = all(item["independent_judge"] for item in outcomes) if outcomes else independent
    quality = aggregate_quality([{**case, "kind": "agent"} for case in planned], outcomes,
                                config=profile, default_kind="agent",
                                independent=independent)
    total = len(planned)
    scored = sum(item["quality"]["status"] in {"passed", "failed"} for item in outcomes)
    return {"cases": outcomes, "quality": quality,
            "metrics": {"case_pass_rate": quality["pass_rate"],
                        "business_result_accuracy": sum(item["core_execution_pass"] for item in outcomes)
                        / total if total else None,
                        "agent_active_execution_ms": sum(item["active_execution_ms"] for item in outcomes),
                        "offline_judge_ms": sum(item["judge_ms"] for item in outcomes)},
            "coverage": {"quality": {"scored": scored, "total": total},
                         "business_scenarios": {"scored": len(outcomes), "total": total}},
            "execution_mode": "isolated_agent_scenarios"}
