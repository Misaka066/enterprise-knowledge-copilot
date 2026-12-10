"""多轮 RAG 场景按 Case 计数，历史只来自当前变体的实际输出。"""
from copy import deepcopy
import time

from app.evaluation.quality import aggregate_quality, assess_quality, case_quality
from app.evaluation.quality import apply_execution_outcome, observed_rag_independence
from app.evaluation.capture import capture_replay_inputs
from app.observability.execution_meter import use_execution_meter
from dataclasses import asdict
from app.observability.budget import ModelBudgetExceededError
from app.rag.execution import RagExecutionEngine, RagExecutionRequest, RagCompleted
from app.rag.prompt import build_context_block
from app.services.eval_service import _judge_runtime

STOP_ERRORS = {"evaluation_execution_revoked", "evaluation_budget_exceeded", "evaluation_domain_budget_exceeded"}


def scenario_quality(turns, config):
    judgments = [t.get("quality", {}) for t in turns]
    def all_known(name):
        values = [q.get(name) for q in judgments]
        return False if False in values else True if values and all(v is True for v in values) else None
    dimensions = {}
    for name in ("process", "result", "expression"):
        values = [q.get("dimensions", {}).get(name) for q in judgments]
        dimensions[name] = min(values) if values and all(isinstance(v, (int, float)) for v in values) else None
    return case_quality({"dimensions": dimensions, "core_pass": all_known("core_pass"),
                         "risk_pass": all_known("risk_pass"),
                         "reasons": list(dict.fromkeys(r for q in judgments for r in q.get("reasons", [])))},
                        config=config)


def replay_input(completed, *, question, history, memories, context):
    return {"question": question, "history": deepcopy(history), "memories": deepcopy(memories),
            "context": context, "messages": deepcopy(completed.messages), "answer": completed.answer,
            "turn_trace": deepcopy(completed.turn_trace),
            "candidates": [{"chunk_id": str(c.chunk_id), "document_id": str(c.document_id),
                            "document_version_id": str(c.document_version_id), "content": c.content,
                            "score": c.score} for c in completed.candidates]}


async def run_rag_scenarios(db, *, cases, kb_id, runtime_settings, quality_config,
                            on_case_completed, engine=None):
    engine = engine or RagExecutionEngine()
    judge = _judge_runtime(runtime_settings, strict=False)
    results = []
    for case in cases:
        started = time.perf_counter()
        history = deepcopy(case.get("history") or [])
        memories = deepcopy(case.get("memories") or [])[:runtime_settings.get("memory_limit", 30)]
        result = {"case_id": case["case_id"], "kind": "rag", "question": case["question"],
                  "tags": case.get("tags", []), "turns": []}
        for turn in case.get("turns") or [case]:
            if turn.get("new_session"):
                history = []
            trace = {"question": turn["question"], "input_history": deepcopy(history)}
            result["turns"].append(trace)
            turn_started = time.perf_counter()
            try:
                completed = None
                with capture_replay_inputs() as captured:
                    async for event in engine.stream(RagExecutionRequest(
                        db=db, question=turn["question"], kb_ids=[kb_id], history=deepcopy(history),
                        memories=deepcopy(memories), runtime_settings=runtime_settings,
                    )):
                        if isinstance(event, RagCompleted):
                            completed = event
                if completed is None:
                    raise RuntimeError("eval_rag_execution_incomplete")
                context = build_context_block(completed.candidates)
                trace.update(generated_answer=completed.answer, execution=completed.execution,
                    response_completion_latency_ms=(time.perf_counter() - turn_started) * 1000,
                    replay_input=replay_input(completed, question=turn["question"], history=history,
                                              memories=memories, context=context))
                trace["replay_input"].update(captured.snapshot())
                generation_inputs = trace["replay_input"].get("module_invocations", {}).get("generation", [])
                if generation_inputs:
                    trace["replay_input"]["messages"] = deepcopy(generation_inputs[-1]["messages"])
                history.extend([{"role": "user", "content": turn["question"]},
                                {"role": "assistant", "content": completed.answer}])
                judge_started = time.perf_counter()
                with use_execution_meter(call_limit=20) as meter:
                    trace["quality"] = await assess_quality(question=turn["question"], answer=completed.answer,
                        expected_answer=turn.get("expected_answer"), context=context,
                        rubric=turn.get("scoring_rubric", case.get("scoring_rubric")), runtime=judge,
                        evidence={"verification_status": completed.verification.status,
                                  "verification_reason": getattr(completed.verification, "reason", None),
                                  "execution": completed.execution, "turn_trace": completed.turn_trace}, config=quality_config)
                trace["judge_invocations"] = [asdict(r) for r in meter.records]
                trace["independent_judge"] = observed_rag_independence(completed.execution, trace["judge_invocations"])
                trace["quality"] = apply_execution_outcome(trace["quality"], execution=completed.execution,
                    verification_reason=getattr(completed.verification, "reason", None), config=quality_config)
                trace["scoring_latency_ms"] = (time.perf_counter() - judge_started) * 1000
            except ModelBudgetExceededError:
                raise
            except Exception as exc:
                if str(exc) in STOP_ERRORS:
                    raise
                trace["error"] = type(exc).__name__
                trace["quality"] = case_quality({"reasons": ["scenario_turn_incomplete"]}, config=quality_config)
                # No invented response enters subsequent history. The remaining planned turns stay unknown.
                for pending in (case.get("turns") or [case])[len(result["turns"]):]:
                    result["turns"].append({"question": pending["question"], "quality": case_quality(None, config=quality_config)})
                break
        result["quality"] = scenario_quality(result["turns"], quality_config)
        result["generated_answer"] = result["turns"][-1].get("generated_answer", "")
        result["case_latency_ms"] = (time.perf_counter() - started) * 1000
        result["response_completion_latency_ms"] = sum(t.get("response_completion_latency_ms", 0) for t in result["turns"])
        result["scoring_latency_ms"] = sum(t.get("scoring_latency_ms", 0) for t in result["turns"])
        results.append(result)
        await on_case_completed(deepcopy(result))
    independent = bool(results) and all(t.get("independent_judge") for r in results for t in r["turns"])
    quality = aggregate_quality(cases, results, config=quality_config, independent=independent)
    return {"cases": results, "quality": quality, "gate": {"status": quality["status"], "passed": quality["status"] == "passed"},
            "scope": "end_to_end", "metrics": {"response_completion_latency_ms": sum(
                r["response_completion_latency_ms"] for r in results) / len(results) if results else None,
                "scoring_latency_ms": sum(r["scoring_latency_ms"] for r in results) / len(results) if results else None}}
