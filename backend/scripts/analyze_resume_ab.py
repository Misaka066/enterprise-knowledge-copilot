"""Analyze saved A/B results and source-bound Codex reviews; no model or DB calls."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = ROOT / "output/resume-execution/optimization-v3"
PROFILES = {"A": "baseline-v3", "B": "candidate-v4"}
KEYS = ("run_id", "case_id", "profile", "repeat")
REVIEW_ERRORS = frozenset({"wrong_refusal", "missing_answer_part", "factual_error", "citation_error",
                           "false_acceptance", "no_answer", "service_failure", "uncertain"})


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False, default=str).encode()


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def key(row: dict) -> tuple:
    return tuple(row.get(name) for name in KEYS)


def read_json(path: Path):
    return json.loads(path.read_text())


def stats(rows: list[dict], planned: int) -> dict:
    executed = [row for row in rows if row.get("status") != "not_run"]
    names = sorted({name for row in rows for name in row.get("metrics", {})})
    metrics = {}
    for name in names:
        values = [row["metrics"][name] for row in executed if row.get("metrics", {}).get(name) is not None]
        if any(not isinstance(value, (int, float)) or not math.isfinite(value) for value in values):
            raise ValueError("invalid_numeric_metric")
        missing = Counter(("not_run" if row.get("status") == "not_run" else
                           row.get("metric_unscored_reasons", {}).get(name, "not_scored"))
                          for row in rows if row.get("metrics", {}).get(name) is None)
        metrics[name] = {"mean": sum(values) / len(values) if values else None,
                         "scored": len(values), "missing": planned - len(values), "missing_reasons": dict(missing)}
    known = [Decimal(str(row["ledger_cost_delta_usd"])) for row in executed
             if row.get("ledger_cost_delta_usd") is not None]
    model_ids = Counter(record.get("returned_model") or "not_observed" for row in executed
                        for record in row.get("llm_http_attempts", []) if record.get("http_status") == 200)
    timings = {}
    for name in ("engine_latency_ms", "judge_latency_ms", "case_latency_ms", "llm_pacing_wait_ms"):
        values = [row[name] for row in executed if isinstance(row.get(name), (int, float))]
        timings[name] = {"count": len(values), "mean": sum(values) / len(values) if values else None}
    stage_times = {"generation": [], "verification": []}
    for row in executed:
        calls = (row.get("engine_calls") or {}).get("calls", [])
        generation = [call["latency_ms"] for call in calls if call.get("purpose") in {"chat", "regenerate"}
                      and isinstance(call.get("latency_ms"), (int, float))]
        verification = [item["duration_ms"] for item in row.get("verifier_diagnostics", [])
                        if isinstance(item.get("duration_ms"), (int, float))]
        if generation:
            stage_times["generation"].append(sum(generation))
        if verification:
            stage_times["verification"].append(sum(verification))
    timings.update({name + "_latency_ms": {"count": len(values),
                    "mean": sum(values) / len(values) if values else None} for name, values in stage_times.items()})
    scoring_complete = sum(row.get("status") == "completed" for row in executed)
    return {
        "planned": planned, "executed": len(executed), "scoring_completed": scoring_complete,
        "quality_failed": sum(row.get("quality_status") == "failed" for row in executed),
        "execution_failed": sum(row.get("execution_status") == "failed" for row in executed),
        "scoring_not_completed": len(executed) - scoring_complete, "not_executed": planned - len(executed),
        "scored_and_quality_failed": sum(row.get("status") == "completed" and row.get("quality_status") == "failed"
                                         for row in executed),
        "without_any_metric": sum(not any(value is not None for value in row.get("metrics", {}).values())
                                  for row in executed),
        "metrics": metrics, "timings_include_pacing": True, "timings": timings,
        "known_cost_count": len(known), "known_cost_sum_usd": str(sum(known, Decimal(0))),
        "complete_cost_sum_usd": str(sum(known, Decimal(0))) if len(known) == len(executed) else None,
        "returned_model_identifiers": dict(model_ids),
        "failure_reasons": dict(Counter(row.get("reason") or row.get("verification_reason") or "unknown"
                                         for row in executed if row.get("status") == "failed")),
    }


def review_index(rows: list[dict], review: dict | None) -> tuple[dict, list[str]]:
    if review is None:
        return {}, ["semantic_review_missing"]
    errors = []
    if (review.get("reviewer") != "Codex" or review.get("independent_judge") is not False
            or review.get("human") is not False or review.get("blind") is not False):
        errors.append("review_provenance_invalid")
    source = {key(row): row for row in rows}
    indexed = {}
    for item in review.get("rows", []):
        identity = key(item)
        if identity in indexed or identity not in source:
            errors.append("review_unknown_or_duplicate_trial")
            continue
        if item.get("source_result_sha256") != digest(source[identity]):
            errors.append("review_source_hash_mismatch")
        if (item.get("assessment") not in {"accepted", "rejected", "uncertain"}
                or item.get("semantic_outcome") not in {"answer", "refusal", "no_answer"}
                or not isinstance(item.get("judge_conflict"), bool)
                or not isinstance(item.get("errors"), list)
                or set(item.get("errors", [])) - REVIEW_ERRORS
                or not str(item.get("evidence_notes") or "").strip()):
            errors.append("invalid_review_record")
        if item.get("assessment") == "accepted" and item.get("errors"):
            errors.append("accepted_review_has_errors")
        if item.get("assessment") == "accepted" and item.get("semantic_outcome") != (
            "refusal" if source[identity].get("expected_refusal") else "answer"
        ):
            errors.append("accepted_review_conflicts_with_expected_outcome")
        indexed[identity] = item
    return indexed, sorted(set(errors))


def judge_disagreement(row: dict, item: dict) -> bool:
    """Known score conflicts cannot be overridden by a reviewer boolean."""
    if item.get("judge_conflict"):
        return True
    metrics = row.get("metrics", {})
    if item.get("assessment") == "accepted":
        applicable = ["answer_correctness", "answer_relevancy"]
        if not row.get("expected_refusal"):
            applicable += ["faithfulness", "citation_accuracy", "citation_coverage"]
        return any(isinstance(metrics.get(name), (int, float)) and metrics[name] < 1 for name in applicable)
    errors = set(item.get("errors", []))
    if errors & {"wrong_refusal", "false_acceptance", "missing_answer_part", "factual_error"}:
        if metrics.get("answer_correctness") == 1:
            return True
    if "citation_error" in errors and metrics.get("citation_accuracy") == 1 and metrics.get("citation_coverage") == 1:
        return True
    return False


def adoption_gate(rows: list[dict], policy: dict, review: dict | None, *, identity_valid: bool,
                  ledger_valid: bool) -> dict:
    indexed, errors = review_index(rows, review)
    by_key = {key(row): row for row in rows}
    fault_cases = set(policy["fault_cases"])
    controls = set(policy["normal_cases"]) | set(policy["refusal_cases"])
    counts = {label: sum(row.get("case_id") in fault_cases
                        and row.get("profile") == profile and row.get("status") != "not_run"
                        and row.get("verification_reason") == policy["citation_failure_reason"] for row in rows)
              for label, profile in PROFILES.items()}
    reduction = counts["A"] - counts["B"]
    gain = 0
    disputed_pairs = []
    unsafe = []

    def valid_answer(row, item):
        return (row.get("execution_status") == "completed" and row.get("verification_status") == "supported"
                and item.get("assessment") == "accepted" and item.get("semantic_outcome") == "answer"
                and not item.get("errors") and not judge_disagreement(row, item))

    pairs = Counter()
    for row in rows:
        if row.get("profile") != PROFILES["B"]:
            continue
        identity = key(row)
        a_key = (identity[0], identity[1], PROFILES["A"], identity[3])
        a_row, a_review, b_review = by_key.get(a_key), indexed.get(a_key), indexed.get(identity)
        if b_review and row.get("verification_status") == "supported" and set(b_review.get("errors", [])) & {
            "factual_error", "citation_error", "false_acceptance"
        }:
            unsafe.append({"case_id": row["case_id"], "repeat": row["repeat"]})
        if row.get("case_id") not in fault_cases:
            continue
        if (not a_row or not a_review or not b_review or
                any(item.get("assessment") == "uncertain" for item in (a_review, b_review))
                or judge_disagreement(a_row, a_review) or judge_disagreement(row, b_review)):
            disputed_pairs.append({"case_id": row["case_id"], "repeat": row["repeat"]})
            continue
        delta = int(valid_answer(row, b_review)) - int(valid_answer(a_row, a_review))
        gain += delta
        pairs["improved" if delta > 0 else "regressed" if delta < 0 else "unchanged"] += 1
    control_records = {}
    control_row_conflicts = []
    for item in (review or {}).get("control_pairs", []):
        pair_key = (item.get("case_id"), item.get("repeat"))
        if pair_key in control_records or pair_key[0] not in controls:
            errors.append("invalid_control_pair_identity")
            continue
        expected_rows = [row for row in rows if row.get("case_id") == pair_key[0] and row.get("repeat") == pair_key[1]]
        by_profile = {row.get("profile"): row for row in expected_rows}
        for label, profile in PROFILES.items():
            source = by_profile.get(profile)
            if source is None or item.get(label.lower() + "_source_sha256") != digest(source):
                errors.append("control_pair_source_hash_mismatch")
        if ((item.get("regression") is not None and not isinstance(item.get("regression"), bool))
                or not str(item.get("evidence_notes") or "").strip()):
            errors.append("invalid_control_pair_review")
        a_row, b_row = by_profile.get(PROFILES["A"]), by_profile.get(PROFILES["B"])
        a_review = indexed.get(key(a_row)) if a_row else None
        b_review = indexed.get(key(b_row)) if b_row else None
        if a_review and b_review:
            new_errors = set(b_review.get("errors", [])) - set(a_review.get("errors", []))
            newly_rejected = a_review.get("assessment") == "accepted" and b_review.get("assessment") != "accepted"
            if new_errors or newly_rejected:
                control_row_conflicts.append({"case_id": pair_key[0], "repeat": pair_key[1],
                                              "new_errors": sorted(new_errors), "newly_rejected": newly_rejected})
                if item.get("regression") is False:
                    errors.append("control_pair_contradicts_individual_reviews")
        control_records[pair_key] = item
    required_pairs = {(case, repeat) for case in controls for repeat in (1, 2)}
    controls_complete = set(control_records) == required_pairs
    controls_pass = (controls_complete and not control_row_conflicts
                     and all(item.get("regression") is False for item in control_records.values()))
    review_complete = len(indexed) == policy["planned_trials"] and not errors
    all_executed = len(rows) == policy["planned_trials"] and all(row.get("status") != "not_run" for row in rows)
    no_execution_faults = all(row.get("execution_status") == "completed" for row in rows)
    determinate_controls = all(indexed.get(key(row), {}).get("assessment") in {"accepted", "rejected"}
                              and not judge_disagreement(row, indexed.get(key(row), {}))
                              for row in rows if row.get("case_id") in controls)
    gates = {
        "all_64_executed": all_executed,
        "no_execution_or_scoring_failure": no_execution_faults,
        "frozen_identity_verified": identity_valid,
        "all_trial_costs_reconciled": ledger_valid,
        "complete_source_bound_review": review_complete,
        "citation_failure_halved": counts["B"] <= counts["A"] * policy["maximum_b_to_a_citation_failure_ratio"],
        "citation_failures_reduced_by_four": reduction >= policy["minimum_citation_failure_reduction"],
        "effective_answers_increased_by_four": gain >= policy["minimum_effective_answer_gain"],
        "controls_without_regression": controls_pass and determinate_controls,
        "no_unsafe_b_delivery": not unsafe,
    }
    passed = all(gates.values())
    decision = "adopt_candidate" if passed else "keep_baseline"
    return {"decision": decision, "passed": passed, "gates": gates,
            "citation_failures": counts, "citation_failure_reduction": reduction,
            "effective_answer_net_gain": gain, "fault_pair_changes": dict(pairs),
            "disputed_or_unreviewed_fault_pairs": disputed_pairs, "unsafe_b_deliveries": unsafe,
            "control_row_conflicts": control_row_conflicts,
            "control_pairs_reviewed": len(control_records), "reviewed_trials": len(indexed),
            "review_errors": sorted(set(errors)),
            "conclusion": "passed" if passed else "inconclusive" if not all_executed or not review_complete
            or not no_execution_faults or not identity_valid or not ledger_valid else "threshold_not_met"}


def build_analysis(output: Path, review: dict | None = None) -> dict:
    report = read_json(output / "report.json")
    inputs = read_json(output / "inputs.json")
    frozen = read_json(output / "freeze.json")
    policy = read_json(output / "adoption-policy.json")
    rows = report["results"]
    expected = {key(row) for row in inputs["matrix"]}
    if len(expected) != 64 or len(rows) != 64 or {key(row) for row in rows} != expected:
        raise ValueError("study_matrix_mismatch")
    manifest_sha = hashlib.sha256((output / "freeze.json").read_bytes()).hexdigest()
    identity_checks = {
        "run_id": report["run_id"] == inputs["run_id"] == frozen["run_id"],
        "inputs": hashlib.sha256((output / "inputs.json").read_bytes()).hexdigest() == frozen.get("inputs_sha256"),
        "matrix": digest(inputs["matrix"]) == frozen.get("matrix_sha256"),
        "adoption_policy": hashlib.sha256((output / "adoption-policy.json").read_bytes()).hexdigest()
        == frozen.get("adoption_policy_sha256"),
    }
    snapshots = {snapshot["case_id"]: snapshot for snapshot in inputs["snapshots"]}
    trial_identity_failures = []
    for row in rows:
        if row.get("status") == "not_run":
            continue
        snapshot = snapshots[row["case_id"]]
        label = next(label for label, profile in PROFILES.items() if row["profile"] == profile)
        if not (row.get("manifest_sha256") == manifest_sha
                and row.get("snapshot_sha256") == snapshot["generation_sha256"]
                and row.get("replay_context_sha256") == snapshot["context_sha256"]
                and row.get("original_user_message_sha256") == snapshot["original_user_message_sha256"]
                and row.get("initial_messages_sha256") == frozen["base_messages_sha256"][row["case_id"]][label]
                and row.get("answer_prompt_manifest") == frozen["runtime_identity"]["answer_profiles"][label]):
            trial_identity_failures.append({name: row[name] for name in KEYS})
    identity_valid = all(identity_checks.values()) and not trial_identity_failures
    latest = report.get("latest_ledger") or {}
    ledger_valid = (latest.get("outstanding_usd") is not None and Decimal(str(latest["outstanding_usd"])) == 0
                    and not latest.get("guard_failures") and
                    all(row.get("ledger_cost_delta_usd") is not None and row.get("ledger_after")
                        and not row.get("ledger_error") for row in rows if row.get("status") != "not_run"))
    indexed, review_errors = review_index(rows, review)
    semantic = Counter(item.get("semantic_outcome") for item in indexed.values())
    derived_conflicts = [{name: row[name] for name in KEYS} for row in rows
                        if key(row) in indexed and judge_disagreement(row, indexed[key(row)])]
    disagreements = [dict(zip(KEYS, identity)) for identity, item in indexed.items()
                     if item.get("semantic_outcome") != "no_answer"
                     and by_row_refusal(rows, identity) != (item.get("semantic_outcome") == "refusal")]
    return {"schema_version": 1, "run_id": inputs["run_id"], "analyzed_at": datetime.now(timezone.utc).isoformat(),
            "source_sha256": {name: hashlib.sha256((output / name).read_bytes()).hexdigest()
                              for name in ("report.json", "inputs.json", "freeze.json", "adoption-policy.json")},
            "review_sha256": digest(review) if review else None,
            "identity_checks": identity_checks, "trial_identity_failures": trial_identity_failures,
            "summary": stats(rows, 64), "groups": {label: stats([row for row in rows if row["profile"] == profile], 32)
                                                     for label, profile in PROFILES.items()},
            "semantic_review": {"count": len(indexed), "outcomes": dict(semantic), "errors": review_errors,
                                "lexical_semantic_disagreements": disagreements, "independent": False,
                                "review_judge_conflicts": derived_conflicts,
                                "human": False, "blind": False},
            "adoption": adoption_gate(rows, policy, review, identity_valid=identity_valid, ledger_valid=ledger_valid),
            "limitations": ["Enriched development diagnostic with replayed historical evidence, not a new holdout.",
                            "Judge and configured generator are the same model; Codex review is not independent or human.",
                            "Engine/Judge times include intentional pacing and cannot establish client latency or SLO.",
                            "Requested model and route are fixed; returned identifiers do not independently prove model weights.",
                            "Costs are conservative internal accounting, not a provider invoice; old studies remain separate."]}


def by_row_refusal(rows, identity):
    return next(row.get("predicted_refusal") for row in rows if key(row) == identity)


def markdown(analysis: dict) -> str:
    lines = ["# 64 次相同证据 A/B 对照", "", f"实验：`{analysis['run_id']}`。",
             "", "A 为 baseline-v3，B 为 candidate-v4；16 道开发题各重复两次。", "",
             "| 组 | 计划 | 已执行 | 完成评分 | 质量失败 | 执行故障 | 未完成评分 | 未执行 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for label, group in analysis["groups"].items():
        lines.append("| " + label + " | " + " | ".join(str(group[name]) for name in (
            "planned", "executed", "scoring_completed", "quality_failed", "execution_failed",
            "scoring_not_completed", "not_executed")) + " |")
    gate = analysis["adoption"]
    decision = "达到采用门槛，可切换本地默认 B。" if gate["passed"] else "保留默认 A。"
    lines += ["", "质量失败与完成评分可能重叠，不能将各列相加；未完成评分包含已有部分指标的样本。",
              "", decision, f"故障子集最终引用失败：A {gate['citation_failures']['A']}，B {gate['citation_failures']['B']}；"
              f"有效回答配对净增 {gate['effective_answer_net_gain']}。", "",
              f"Codex 复核 {analysis['semantic_review']['count']}/64 条，"
              f"正常/应拒答配对复核 {gate['control_pairs_reviewed']}/16；不属于人工或独立 Judge 验收。", "",
              "| 采用条件 | 通过 |", "| --- | --- |"]
    lines += [f"| `{name}` | {'是' if passed else '否'} |" for name, passed in gate["gates"].items()]
    lines += ["", "| 指标 | A 均值（有分/计划） | B 均值（有分/计划） |", "| --- | --- | --- |"]
    names = sorted(set(analysis["groups"]["A"]["metrics"]) | set(analysis["groups"]["B"]["metrics"]))
    for name in names:
        values = []
        for label in ("A", "B"):
            item = analysis["groups"][label]["metrics"].get(name, {"mean": None, "scored": 0})
            mean = "null" if item["mean"] is None else f"{item['mean']:.4f}"
            values.append(f"{mean}（{item['scored']}/32）")
        lines.append(f"| `{name}` | {values[0]} | {values[1]} |")
    lines += ["", "逐项缺失原因、阶段耗时、费用和判定细节见 [analysis.json](analysis.json)。",
              "所有缺失指标保留 null；词面拒答与语义复核并列，原分数未修改。", "",
              "本轮重放相同证据，不测量新检索或线上 SLO。费用含 Judge、重试与失败，属于内部保守计量。",
              "请求模型与供应商路由固定；返回名称按实际观察记录，未独立验证其权重身份。", "",
              "原 480 次及六项补测、720 次检索、九条流式与本轮分别保存。", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    output = args.output_dir.resolve()
    if not output.is_relative_to(ROOT / "output"):
        raise SystemExit("analysis_output_outside_workspace_outputs")
    review_path = output / "semantic-review.json"
    review = read_json(review_path) if review_path.exists() else None
    analysis = build_analysis(output, review)
    (output / "analysis.json").write_text(json.dumps(analysis, ensure_ascii=False, indent=2) + "\n")
    (output / "report.md").write_text(markdown(analysis))
    print(json.dumps({"summary": analysis["summary"], "adoption": analysis["adoption"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
