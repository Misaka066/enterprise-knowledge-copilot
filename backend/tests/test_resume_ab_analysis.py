"""The adoption gate must not reward reclassified failures or incomplete evidence."""

from copy import deepcopy
import hashlib
import json

import pytest

from scripts.analyze_resume_ab import adoption_gate, build_analysis, digest, key, stats


@pytest.fixture
def study():
    faults = [f"rag-dev-{number:03d}" for number in (15, 19, 44, 53, 54, 60, 68, 80)]
    normals = [f"rag-dev-{number:03d}" for number in (1, 3, 32, 77)]
    refusals = [f"rag-dev-{number:03d}" for number in (5, 22, 39, 63)]
    policy = {"planned_trials": 64, "fault_cases": faults, "normal_cases": normals, "refusal_cases": refusals,
              "citation_failure_reason": "missing_or_invalid_citation",
              "maximum_b_to_a_citation_failure_ratio": .5, "minimum_citation_failure_reduction": 4,
              "minimum_effective_answer_gain": 4}
    rows, reviews = [], []
    for case in faults + normals + refusals:
        for repeat in (1, 2):
            for profile in ("baseline-v3", "candidate-v4"):
                failed = case in faults and profile == "baseline-v3"
                refusal = failed or case in refusals
                row = {"run_id": "test", "case_id": case, "repeat": repeat, "profile": profile,
                       "status": "failed" if failed else "completed", "execution_status": "completed",
                       "quality_status": "failed" if failed else "scored", "expected_refusal": case in refusals,
                       "verification_status": "unsupported" if refusal else "supported",
                       "verification_reason": "missing_or_invalid_citation" if failed else "no_context" if refusal else "supported",
                       "metrics": {"answer_correctness": 0 if failed else 1}, "ledger_cost_delta_usd": "0.001"}
                rows.append(row)
                reviews.append({**{name: row[name] for name in ("run_id", "case_id", "profile", "repeat")},
                                "source_result_sha256": digest(row), "assessment": "rejected" if failed else "accepted",
                                "semantic_outcome": "refusal" if refusal else "answer", "judge_conflict": False,
                                "errors": ["wrong_refusal"] if failed else [], "evidence_notes": "fixture evidence checked"})
    review = {"reviewer": "Codex", "independent_judge": False, "human": False, "blind": False,
              "rows": reviews, "control_pairs": []}
    for case in normals + refusals:
        for repeat in (1, 2):
            selected = [row for row in rows if row["case_id"] == case and row["repeat"] == repeat]
            review["control_pairs"].append({"case_id": case, "repeat": repeat, "a_source_sha256": digest(selected[0]),
                                            "b_source_sha256": digest(selected[1]), "regression": False,
                                            "evidence_notes": "No new control error."})
    return rows, policy, review


def evaluate(study, **kwargs):
    rows, policy, review = study
    return adoption_gate(rows, policy, review, identity_valid=kwargs.get("identity_valid", True),
                         ledger_valid=kwargs.get("ledger_valid", True))


def refresh_review(row, review):
    item = next(item for item in review["rows"] if key(item) == key(row))
    item["source_result_sha256"] = digest(row)
    return item


def test_complete_paired_improvement_passes(study):
    result = evaluate(study)
    assert result["passed"] and result["decision"] == "adopt_candidate"
    assert result["citation_failures"] == {"A": 16, "B": 0}
    assert result["effective_answer_net_gain"] == 16
    assert result["control_pairs_reviewed"] == 16


def test_replacing_citation_failures_with_refusals_cannot_pass(study):
    rows, policy, review = study
    for row in rows:
        if row["case_id"] in policy["fault_cases"] and row["profile"] == "candidate-v4":
            row.update(verification_status="unsupported", verification_reason="no_context", quality_status="failed")
            refresh_review(row, review).update(assessment="rejected", semantic_outcome="refusal", errors=["wrong_refusal"])
    result = evaluate(study)
    assert result["citation_failure_reduction"] == 16
    assert result["effective_answer_net_gain"] == 0 and not result["passed"]


@pytest.mark.parametrize("condition", ["ledger_valid", "identity_valid"])
def test_missing_financial_or_configuration_evidence_blocks_adoption(study, condition):
    assert not evaluate(study, **{condition: False})["passed"]


def test_one_execution_failure_keeps_baseline_despite_good_scores(study):
    rows, _, review = study
    rows[0].update(status="failed", execution_status="failed", metrics={"answer_correctness": 1})
    refresh_review(rows[0], review)
    result = evaluate(study)
    assert not result["gates"]["no_execution_or_scoring_failure"]
    assert result["conclusion"] == "inconclusive"


def test_unbound_or_disputed_reviews_do_not_create_improvement(study):
    rows, policy, review = study
    for item in review["rows"]:
        if item["case_id"] in policy["fault_cases"]:
            item["judge_conflict"] = True
    result = evaluate(study)
    assert result["effective_answer_net_gain"] == 0
    assert len(result["disputed_or_unreviewed_fault_pairs"]) == 16
    review["rows"][0]["source_result_sha256"] = "changed-source"
    assert "review_source_hash_mismatch" in evaluate(study)["review_errors"]


def test_control_regression_is_a_veto(study):
    _, _, review = study
    review["control_pairs"][0]["regression"] = True
    result = evaluate(study)
    assert result["effective_answer_net_gain"] == 16
    assert not result["gates"]["controls_without_regression"] and not result["passed"]


def test_false_control_pair_flag_cannot_hide_new_wrong_refusal(study):
    rows, policy, review = study
    row = next(row for row in rows if row["case_id"] == policy["normal_cases"][0]
               and row["repeat"] == 1 and row["profile"] == "candidate-v4")
    row.update(verification_status="unsupported", verification_reason="no_context", quality_status="failed")
    row["metrics"]["answer_correctness"] = 0
    refresh_review(row, review).update(assessment="rejected", semantic_outcome="refusal", errors=["wrong_refusal"])
    pair = next(pair for pair in review["control_pairs"] if pair["case_id"] == row["case_id"] and pair["repeat"] == 1)
    pair["b_source_sha256"] = digest(row)
    assert pair["regression"] is False
    result = evaluate(study)
    assert not result["passed"] and not result["gates"]["controls_without_regression"]
    assert "control_pair_contradicts_individual_reviews" in result["review_errors"]


def test_negative_original_judge_cannot_be_overridden_by_false_conflict_flag(study):
    rows, policy, review = study
    for row in rows:
        if row["case_id"] in policy["fault_cases"] and row["profile"] == "candidate-v4":
            row.update(quality_status="failed")
            row["metrics"]["answer_correctness"] = 0
            item = refresh_review(row, review)
            assert item["assessment"] == "accepted" and item["judge_conflict"] is False
    result = evaluate(study)
    assert not result["passed"] and result["effective_answer_net_gain"] == 0
    assert len(result["disputed_or_unreviewed_fault_pairs"]) == 16


def test_unknown_costs_null_metrics_and_overlapping_counts_remain_explicit(study):
    rows = deepcopy(study[0][:2])
    rows[0].update(ledger_cost_delta_usd=None, metrics={"answer_correctness": 0, "citation_accuracy": None},
                   metric_unscored_reasons={"citation_accuracy": "no_valid_citations"})
    rows[1].update(status="completed", quality_status="failed", metrics={"answer_correctness": 0, "citation_accuracy": None})
    result = stats(rows, 2)
    assert result["quality_failed"] == 2 and result["scoring_completed"] == 1
    assert result["scored_and_quality_failed"] == 1
    assert result["metrics"]["citation_accuracy"]["mean"] is None
    assert result["metrics"]["citation_accuracy"]["missing"] == 2
    assert result["complete_cost_sum_usd"] is None and result["known_cost_count"] == 1


def test_partial_study_cannot_pass(study):
    rows, _, review = study
    rows[-1].update(status="not_run", execution_status="not_run", quality_status="not_run", metrics={})
    refresh_review(rows[-1], review)
    result = evaluate(study)
    assert not result["gates"]["all_64_executed"] and result["conclusion"] == "inconclusive"


def test_analysis_checks_frozen_policy_and_exact_trial_input_hashes(study, tmp_path):
    rows, policy, _ = study

    def write(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value))
        return hashlib.sha256(path.read_bytes()).hexdigest()

    snapshots = [{"case_id": case, "generation_sha256": "generation-" + case,
                  "context_sha256": "context-" + case, "original_user_message_sha256": "message-" + case}
                 for case in sorted({row["case_id"] for row in rows})]
    inputs = {"run_id": "test", "snapshots": snapshots,
              "matrix": [{name: row[name] for name in ("run_id", "case_id", "profile", "repeat")} for row in rows]}
    manifests = {"A": {"prompt_id": "rag_answer", "semantic_version": "rag-answer-v3", "canonical_sha256": "a"},
                 "B": {"prompt_id": "rag_answer", "semantic_version": "rag-answer-v4", "canonical_sha256": "b"}}
    frozen = {"run_id": "test", "inputs_sha256": write("inputs.json", inputs),
              "matrix_sha256": digest(inputs["matrix"]), "adoption_policy_sha256": write("adoption-policy.json", policy),
              "runtime_identity": {"answer_profiles": manifests},
              "base_messages_sha256": {item["case_id"]: {"A": "messages-A", "B": "messages-B"} for item in snapshots}}
    manifest_hash = write("freeze.json", frozen)
    for row in rows:
        label = "A" if row["profile"] == "baseline-v3" else "B"
        row.update(manifest_sha256=manifest_hash, snapshot_sha256="generation-" + row["case_id"],
                   replay_context_sha256="context-" + row["case_id"],
                   original_user_message_sha256="message-" + row["case_id"],
                   initial_messages_sha256="messages-" + label, answer_prompt_manifest=manifests[label],
                   ledger_after={"outstanding_usd": "0"})
    report = {"run_id": "test", "results": rows, "latest_ledger": {"outstanding_usd": "0", "guard_failures": []}}
    write("report.json", report)
    analysis = build_analysis(tmp_path)
    assert all(analysis["identity_checks"].values()) and not analysis["trial_identity_failures"]
    changed = {**policy, "minimum_effective_answer_gain": 0}
    write("adoption-policy.json", changed)
    assert not build_analysis(tmp_path)["identity_checks"]["adoption_policy"]
    write("adoption-policy.json", policy)
    rows[0]["snapshot_sha256"] = "different-evidence"
    write("report.json", report)
    assert len(build_analysis(tmp_path)["trial_identity_failures"]) == 1
