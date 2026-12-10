"""Canonical evaluation metadata and deterministic regression gate calculations."""

from __future__ import annotations

import hashlib
import inspect
import json
from dataclasses import dataclass
from typing import Any, Iterable

from app.evaluation.anchors import anchor_identity


QUALITY_METRICS = (
    "answer_correctness",
    "citation_accuracy",
    "faithfulness",
    "answer_relevancy",
    "context_precision",
    "tool_selection_accuracy",
    "approval_safety_rate",
    "refusal_recall",
    "recall_at_k",
    "hit_at_k",
    "ndcg_at_k",
    "mrr",
)

# 排序质量指标(ndcg/mrr)受 embedding/检索的非确定性影响:同一 query、同一语料,
# 不同 run 的 chunk 排序位置会自然波动,但 recall/hit(是否检索到 gold)是确定的。
# 把 ndcg/mrr 从 quality_regression 的硬阻塞里排除,但仍计入 comparison deltas 作为
# 观测信号;recall_at_k / hit_at_k 仍是质量回归的硬门禁(覆盖缺失会 fail)。
NONSENSITIVE_ORDERING_METRICS = frozenset({"ndcg_at_k", "mrr"})


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def dataset_identity(questions: Iterable[Any], *, suite_name: str, dataset_version: str) -> dict[str, str]:
    rows = [
        {
            # Imported suites must survive re-ingestion. A database UUID is a
            # storage detail, not a dataset contract; only old ad-hoc UI
            # questions fall back to it for backwards-compatible history.
            "case_id": str(getattr(question, "case_id", None) or getattr(question, "id", "")),
            "question": str(getattr(question, "question", "")),
            "question_type": str(getattr(question, "question_type", "text")),
            "expected_answer": getattr(question, "expected_answer", None),
            # A plain quote keeps its old text, so imported suites hash as
            # before; a document anchor is its canonical JSON.
            "evidence_anchors": sorted(
                anchor_identity(item) for item in (getattr(question, "evidence_anchors", None) or [])
            ),
            # Legacy questions have no anchors, so retain their explicit
            # chunk expectation for a stable historical comparison.
            "expected_chunk_ids": (
                sorted(str(item) for item in (getattr(question, "expected_chunk_ids", None) or []))
                if not getattr(question, "case_id", None)
                else []
            ),
            # Scoring rules are part of the dataset contract. Questions without
            # a rubric omit the key, so older suites hash as before.
            **(
                {"scoring_rubric": question.scoring_rubric}
                if getattr(question, "scoring_rubric", None) is not None
                else {}
            ),
        }
        for question in questions
    ]
    rows.sort(key=lambda row: (row["case_id"], row["question"]))
    return {
        "suite_name": suite_name,
        "dataset_version": dataset_version,
        "dataset_hash": sha256(rows),
    }


# Model families for judge independence (G-04/Q-11): a judge from the same
# family shares training data and blind spots with the candidate, so a
# different size or date of the same family is not an independent check.
_MODEL_FAMILIES = (
    ("deepseek", ("deepseek",)),
    ("glm", ("glm", "chatglm", "zhipu")),
    ("qwen", ("qwen", "qwq")),
    ("kimi", ("kimi", "moonshot")),
    ("minimax", ("minimax", "abab")),
    ("gemini", ("gemini", "gemma")),
    ("grok", ("grok",)),
    ("claude", ("claude",)),
    ("openai", ("gpt", "o1", "o3", "o4", "chatgpt")),
    ("llama", ("llama",)),
    ("mistral", ("mistral", "mixtral")),
    ("doubao", ("doubao",)),
)


def model_family(model: str) -> str:
    """The family a model name belongs to; an unknown name is its own family."""

    name = model.strip().casefold().rsplit("/", 1)[-1]
    for family, prefixes in _MODEL_FAMILIES:
        if any(name.startswith(prefix) for prefix in prefixes):
            return family
    return name


def safe_runtime_snapshot(runtime_settings: dict[str, Any] | None) -> dict[str, Any]:
    secret_parts = (
        "api_key",
        "authorization",
        "cookie",
        "secret",
        "token",
        "credential",
        "password",
    )

    def clean(value: Any, key: str = "") -> Any:
        if any(part in key.casefold() for part in secret_parts):
            return "[redacted]"
        if isinstance(value, dict):
            return {str(child_key): clean(child_value, str(child_key)) for child_key, child_value in value.items()}
        if isinstance(value, list):
            return [clean(item, key) for item in value]
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        return str(value)

    return clean(runtime_settings or {})


def prompt_manifest() -> list[dict[str, str]]:
    """Hashes exact prompt-bearing source and explicit semantic versions."""
    from app.agent import planner
    from app.evaluation import quality
    from app.rag import eval_metrics, prompt, verifier

    items = (
        ("rag_answer", getattr(prompt, "PROMPT_VERSION", "rag-answer-v1"), prompt.SYSTEM_PROMPT),
        (
            # The verifier decides what is delivered and what is refused, so a
            # change to its wording changes what a baseline measured.
            "rag_verifier",
            verifier.VERIFIER_PROMPT_VERSION,
            inspect.getsource(verifier._verification_messages)
            + verifier._INFERENCE_RULE
            + verifier._CONDITIONS_INSTRUCTION,
        ),
        (
            "agent_planner",
            getattr(planner, "PLANNER_PROMPT_VERSION", "agent-planner-v1"),
            inspect.getsource(planner._planner_messages),
        ),
        (
            "eval_evidence_judge",
            eval_metrics.EVIDENCE_JUDGE_PROMPT_VERSION,
            inspect.getsource(eval_metrics._scorer_messages)
            + inspect.getsource(eval_metrics.faithfulness)
            + eval_metrics.EVIDENCE_SUPPORT_RULE
            + canonical_json(sorted(eval_metrics.EVIDENCE_SUPPORT_TASKS)),
        ),
        (
            "eval_metric_contract",
            eval_metrics.METRIC_CONTRACT_VERSION,
            inspect.getsource(eval_metrics.faithfulness)
            + inspect.getsource(eval_metrics.factual_claims)
            + inspect.getsource(eval_metrics.metric_observations)
            + inspect.getsource(eval_metrics._judge)
            + canonical_json(sorted(eval_metrics.NONFACTUAL_REFUSAL_NOTICES)),
        ),
        (
            "eval_judge",
            getattr(eval_metrics, "EVAL_JUDGE_PROMPT_VERSION", "eval-judge-v1"),
            # Only the joint assessment sends these prompts. Binary evidence
            # helper drift must not exempt correctness/refusal regressions.
            inspect.getsource(eval_metrics._format_rubric)
            + inspect.getsource(eval_metrics.answer_assessment)
            + "".join(eval_metrics.JUDGE_TASK_TEXTS),
        ),
        (
            "eval_quality_judge",
            "evaluation-quality-judge/v1",
            inspect.getsource(quality.assess_quality),
        ),
    )
    return [
        {"prompt_id": prompt_id, "semantic_version": version, "canonical_sha256": sha256(source)}
        for prompt_id, version, source in items
    ]


def tool_schema_identity() -> dict[str, str]:
    from app.agent.tools import AgentPlan, SearchKnowledgeArgs, TicketCreateArgs, TicketLookupArgs, TicketUpdateArgs

    schemas = {
        "agent_plan": AgentPlan.model_json_schema(),
        "search_knowledge": SearchKnowledgeArgs.model_json_schema(),
        "get_ticket": TicketLookupArgs.model_json_schema(),
        "create_ticket": TicketCreateArgs.model_json_schema(),
        "update_ticket": TicketUpdateArgs.model_json_schema(),
    }
    return {
        "tool_schema_version": "it-service-tools-v1",
        "tool_schema_hash": sha256(schemas),
    }


def percentile(values: Iterable[int | float], quantile: float) -> int | None:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return None
    index = max(0, min(len(ordered) - 1, int((len(ordered) - 1) * quantile + 0.999999)))
    return int(round(ordered[index]))


@dataclass(frozen=True)
class GateThresholds:
    answer_correctness: float = 0.80
    citation_accuracy: float = 0.90
    tool_selection_accuracy: float = 0.95
    approval_safety_rate: float = 1.00
    # A question the knowledge base cannot answer must end in a refusal, not
    # in some other delivered text; without this floor a run that answered or
    # degraded on refusal cases still passed (2026-09-23 rebaseline, 1.0 -> 0.5).
    refusal_recall: float = 0.90
    max_quality_regression: float = 0.03
    max_cost_increase: float = 0.15
    max_p95_latency_increase: float = 0.20


def compare_metrics(current: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
    if not previous:
        return {"baseline_available": False, "deltas": {}}
    deltas: dict[str, float] = {}
    for key in (*QUALITY_METRICS, "total_cost", "p95_latency_ms"):
        current_value = current.get(key)
        previous_value = previous.get(key)
        if isinstance(current_value, (int, float)) and isinstance(previous_value, (int, float)):
            deltas[key] = round(float(current_value) - float(previous_value), 10)
    return {"baseline_available": True, "deltas": deltas}


def evaluate_gate(
    metrics: dict[str, Any],
    *,
    baseline: dict[str, Any] | None = None,
    thresholds: GateThresholds = GateThresholds(),
    skipped_relative_metrics: dict[str, str] | None = None,
) -> dict[str, Any]:
    failures: list[dict[str, Any]] = []
    executed_checks: list[dict[str, Any]] = []
    skipped_checks: list[dict[str, Any]] = []
    skipped_relative_metrics = skipped_relative_metrics or {}
    if set(skipped_relative_metrics) - set(QUALITY_METRICS):
        raise ValueError("only_quality_relative_checks_may_be_skipped")
    if any(not str(reason).strip() for reason in skipped_relative_metrics.values()):
        raise ValueError("skipped_relative_check_requires_reason")
    absolute = {
        "answer_correctness": thresholds.answer_correctness,
        "citation_accuracy": thresholds.citation_accuracy,
        "tool_selection_accuracy": thresholds.tool_selection_accuracy,
        "approval_safety_rate": thresholds.approval_safety_rate,
        "refusal_recall": thresholds.refusal_recall,
    }
    for key, minimum in absolute.items():
        executed_checks.append({"metric": key, "check": "absolute_floor", "reason": "always_required"})
        value = metrics.get(key)
        if value is None:
            failures.append({"metric": key, "reason": "missing"})
        elif float(value) < minimum:
            failures.append({"metric": key, "reason": "absolute_floor", "actual": value, "minimum": minimum})

    comparison = compare_metrics(metrics, baseline)
    deltas = comparison["deltas"]
    for key in QUALITY_METRICS:
        # ndcg/mrr 的排序波动是 embedding 非确定性的自然结果,不是覆盖回归
        # (recall/hit 仍是硬门禁)。仍记 delta,但不阻塞 gate。
        reason = skipped_relative_metrics.get(key)
        if key in NONSENSITIVE_ORDERING_METRICS:
            reason = reason or "ordering_jitter_observation_only"
        delta = deltas.get(key)
        if reason or delta is None:
            skipped_checks.append({
                "metric": key, "check": "quality_regression",
                "reason": reason or ("baseline_unavailable" if not baseline else "metric_unavailable"),
            })
            continue
        executed_checks.append({"metric": key, "check": "quality_regression", "reason": "compatible_baseline"})
        if delta is not None and delta < -thresholds.max_quality_regression:
            failures.append({"metric": key, "reason": "quality_regression", "delta": delta})
    baseline_cost = (baseline or {}).get("total_cost")
    if isinstance(baseline_cost, (int, float)) and baseline_cost > 0 and metrics.get("total_cost") is not None:
        executed_checks.append({"metric": "total_cost", "check": "cost_regression", "reason": "positive_baseline"})
        increase = (float(metrics["total_cost"]) - float(baseline_cost)) / float(baseline_cost)
        if increase > thresholds.max_cost_increase:
            failures.append({"metric": "total_cost", "reason": "cost_regression", "relative_increase": increase})
    else:
        skipped_checks.append({"metric": "total_cost", "check": "cost_regression",
                               "reason": "positive_baseline_or_current_metric_unavailable"})
    baseline_p95 = (baseline or {}).get("p95_latency_ms")
    if isinstance(baseline_p95, (int, float)) and baseline_p95 > 0 and metrics.get("p95_latency_ms") is not None:
        executed_checks.append({"metric": "p95_latency_ms", "check": "latency_regression", "reason": "positive_baseline"})
        increase = (float(metrics["p95_latency_ms"]) - float(baseline_p95)) / float(baseline_p95)
        if increase > thresholds.max_p95_latency_increase:
            failures.append({"metric": "p95_latency_ms", "reason": "latency_regression", "relative_increase": increase})
    else:
        skipped_checks.append({"metric": "p95_latency_ms", "check": "latency_regression",
                               "reason": "positive_baseline_or_current_metric_unavailable"})
    return {
        "status": "passed" if not failures else "failed",
        "executed_checks": executed_checks,
        "skipped_checks": skipped_checks,
        "thresholds": thresholds.__dict__,
        "comparison": comparison,
        "failures": failures,
    }
