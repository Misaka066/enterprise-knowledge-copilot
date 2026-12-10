import asyncio
import unittest
import json
import inspect
import tempfile
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.config import settings
from app.evaluation.baseline import (
    BASELINE_METRICS,
    BaselineValidationError,
    build_promoted_payload,
    candidate_content_hash,
    load_baseline_file,
    validate_baseline_payload,
    validate_candidate_payload,
)
from app.evaluation.provenance import (
    canonical_json,
    compare_metrics,
    dataset_identity,
    evaluate_gate,
    safe_runtime_snapshot,
    sha256,
    tool_schema_identity,
)
from app.evaluation.suite import load_evaluation_suite
from app.services.eval_service import EvalJudgeConfigurationError, _judge_runtime
from scripts.real_provider_eval import (
    RealEvaluationError,
    _load_comparison_baseline,
    _comparison_baseline_context,
    _comparison_contract,
    _scoring_contract,
    _baseline_applicable_case_ids,
    _relative_checks_for_case_selection,
    selected_rag_cases,
    _run,
    _run_eval_for_suite,
    _structured_call_policy,
)
from scripts.real_provider_preflight import (
    _fingerprint_state_check,
    _vector_dimension,
)


class EvaluationProvenanceTest(unittest.TestCase):
    def test_real_provider_suite_contains_executable_refusal_cases(self) -> None:
        suite = load_evaluation_suite(
            Path(__file__).parents[1] / "evals" / "real_provider_it_ops_v1.json"
        )

        refusal_cases = [
            case for case in suite.rag_cases if case["expected_outcome"] == "refusal"
        ]
        self.assertGreaterEqual(len(refusal_cases), 2)
        self.assertTrue(all(case["evidence_anchors"] == [] for case in refusal_cases))

    def test_protected_baseline_requires_approval_and_complete_metrics(self) -> None:
        # 用夹具而不是仓库里的 baseline 文件断言契约：后者是会被 promotion 正常
        # 改写的产物，把它的当期状态写进断言会让治理动作看起来像回归。
        payload = {
            "approved": False,
            "suite": "it-ops",
            "version": "1.0.0",
            "dataset_hash": "hash",
            "metrics": {},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(
                BaselineValidationError, "protected_baseline_not_approved"
            ):
                load_baseline_file(
                    path,
                    suite_name="it-ops",
                    dataset_version="1.0.0",
                    dataset_hash="hash",
                )

    def test_shipped_protected_baseline_matches_the_shipped_suite(self) -> None:
        root = Path(__file__).parents[1]
        suite = load_evaluation_suite(root / "evals" / "real_provider_it_ops_v1.json")

        metrics = load_baseline_file(
            root / "evals" / "baselines" / "real_provider_it_ops_v1.json",
            suite_name=suite.suite_name,
            dataset_version=suite.version,
            dataset_hash=suite.dataset_hash,
        )

        self.assertIsNotNone(metrics)

    def test_write_candidate_does_not_skip_stale_comparison_baseline(self) -> None:
        suite = load_evaluation_suite(
            Path(__file__).parents[1] / "evals" / "real_provider_it_ops_v1.json"
        )
        stale = {
            "approved": True,
            "suite": suite.suite_name,
            "version": "0.9.0",
            "dataset_hash": "stale-hash",
            "source_run_id": "run-old",
            "generated_at": "2026-07-19T00:00:00Z",
            "metrics": {name: 1.0 for name in BASELINE_METRICS},
        }
        with tempfile.TemporaryDirectory() as directory:
            baseline = Path(directory) / "baseline.json"
            baseline.write_text(json.dumps(stale), encoding="utf-8")

            with self.assertRaisesRegex(RealEvaluationError, "protected_baseline_identity_mismatch"):
                _load_comparison_baseline(baseline, suite, write_baseline=True)
            with self.assertRaisesRegex(
                RealEvaluationError, "protected_baseline_identity_mismatch"
            ):
                _load_comparison_baseline(baseline, suite, write_baseline=False)

    def test_rebaseline_retains_protected_metrics_and_only_skips_changed_scoring(self) -> None:
        suite = load_evaluation_suite(Path(__file__).parents[1] / "evals" / "real_provider_it_ops_v1.json")
        payload = {
            "approved": True, "suite": suite.suite_name, "version": suite.version,
            "dataset_hash": suite.dataset_hash, "source_run_id": "external-run",
            "generated_at": "2026-09-27T00:00:00Z",
            "metrics": {name: 1.0 for name in BASELINE_METRICS},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            path.write_text(json.dumps(payload))
            with self.assertRaisesRegex(RealEvaluationError, "scoring_contract_mismatch"):
                _load_comparison_baseline(path, suite, write_baseline=True)
            metrics, provenance, skipped = _comparison_baseline_context(path, suite, rebaseline=True)
            self.assertEqual(payload["metrics"], metrics)
            self.assertEqual("external-run", provenance["source_run_id"])
            self.assertEqual({}, skipped)
            payload.update(scoring_contract=_scoring_contract(), comparison_contract=_comparison_contract(suite))
            path.write_text(json.dumps(payload))
            self.assertEqual(metrics, _load_comparison_baseline(path, suite, write_baseline=True))

    def test_joint_prompt_source_drift_blocks_normal_mode_without_version_change(self) -> None:
        from app.rag import eval_metrics

        suite = load_evaluation_suite(Path(__file__).parents[1] / "evals" / "real_provider_it_ops_v1.json")
        original_contract = _scoring_contract()
        payload = {
            "approved": True, "suite": suite.suite_name, "version": suite.version,
            "dataset_hash": suite.dataset_hash, "source_run_id": "external-run",
            "generated_at": "2026-09-27T00:00:00Z",
            "metrics": {name: 1.0 for name in BASELINE_METRICS},
            "scoring_contract": original_contract, "comparison_contract": _comparison_contract(suite),
        }
        original_source = inspect.getsource

        def changed_source(function):
            source = original_source(function)
            if function is eval_metrics.answer_assessment:
                return source.replace("知识库证据:", "独立核验的知识库证据:")
            return source

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            path.write_text(json.dumps(payload))
            self.assertEqual(payload["metrics"], _load_comparison_baseline(path, suite))
            with patch("app.evaluation.provenance.inspect.getsource", side_effect=changed_source):
                current_contract = _scoring_contract()
                self.assertEqual(original_contract["joint_judge_prompt_version"],
                                 current_contract["joint_judge_prompt_version"])
                self.assertNotEqual(original_contract["joint_judge_prompt_sha256"],
                                    current_contract["joint_judge_prompt_sha256"])
                with self.assertRaisesRegex(RealEvaluationError, "scoring_contract_mismatch"):
                    _load_comparison_baseline(path, suite, write_baseline=True)
                self.assertEqual(payload["metrics"], _load_comparison_baseline(path, suite, rebaseline=True))

    def test_matching_legacy_vision_exclusions_keep_unchanged_quality_gates(self) -> None:
        suite = load_evaluation_suite(
            Path(__file__).parents[1] / "evals" / "it_ops_multiformat_v1" / "manifest.json", split="dev")
        selected, excluded = selected_rag_cases(suite, set())
        self.assertTrue(excluded)
        baseline_ids = _baseline_applicable_case_ids(
            {"runtime_fingerprint": {"enable_vision_fallback": False}}, suite, _comparison_contract(suite))
        provenance = {"rebaseline": True, "applicable_case_ids": baseline_ids}
        revised = {key: "explicit_scoring_rebaseline" for key in ("answer_correctness", "refusal_recall")}
        skipped = _relative_checks_for_case_selection(provenance, selected, revised)
        self.assertEqual(revised, skipped)
        metrics = {name: 1.0 for name in BASELINE_METRICS}
        gate = evaluate_gate({**metrics, "citation_accuracy": 0.95, "faithfulness": 0.8},
                             baseline=metrics, skipped_relative_metrics=skipped)
        failures = {(row["metric"], row["reason"]) for row in gate["failures"]}
        self.assertIn(("citation_accuracy", "quality_regression"), failures)
        self.assertIn(("faithfulness", "quality_regression"), failures)
        # A promoted candidate records the exact set; ordinary runs may reuse it.
        self.assertEqual({}, _relative_checks_for_case_selection(
            {**provenance, "rebaseline": False}, selected, {}))
        with self.assertRaisesRegex(RealEvaluationError, "question_denominator_mismatch"):
            _relative_checks_for_case_selection({**provenance, "rebaseline": False}, suite.rag_cases, {})
        changed = _relative_checks_for_case_selection(provenance, suite.rag_cases, revised)
        self.assertIn("citation_accuracy", changed)
        self.assertNotIn("total_cost", changed)
        self.assertNotIn("p95_latency_ms", changed)
        self.assertIsNone(_baseline_applicable_case_ids(
            {"runtime_fingerprint": {"enable_vision_fallback": True}}, suite, _comparison_contract(suite)))
        self.assertEqual(baseline_ids, _baseline_applicable_case_ids(
            {}, suite, {"applicable_case_ids": baseline_ids}))

    def test_rebaseline_reports_changed_algorithm_without_dropping_cost_baseline(self) -> None:
        suite = load_evaluation_suite(Path(__file__).parents[1] / "evals" / "real_provider_it_ops_v1.json")
        contract = _comparison_contract(suite)
        contract["metric_denominators"]["faithfulness"] = "old_denominator"
        payload = {
            "approved": True, "suite": suite.suite_name, "version": suite.version,
            "dataset_hash": suite.dataset_hash, "source_run_id": "external-run",
            "generated_at": "2026-09-27T00:00:00Z",
            "metrics": {name: 1.0 for name in BASELINE_METRICS},
            "scoring_contract": _scoring_contract(), "comparison_contract": contract,
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            path.write_text(json.dumps(payload))
            metrics, _, skipped = _comparison_baseline_context(path, suite, rebaseline=True)
            self.assertEqual(1.0, metrics["total_cost"])
            self.assertEqual("metric_denominators_changed", skipped["faithfulness"])
            self.assertNotIn("citation_accuracy", skipped)
            with self.assertRaisesRegex(RealEvaluationError, "comparison_contract_mismatch"):
                _comparison_baseline_context(path, suite)

    def test_rebaseline_requires_verified_old_suite_and_rejects_changed_questions(self) -> None:
        suite = load_evaluation_suite(Path(__file__).parents[1] / "evals" / "real_provider_it_ops_v1.json")
        cases = [{**case, "scoring_rubric": {"required": ["new rubric"], "optional": [], "forbidden": []}}
                 for case in suite.rag_cases]
        updated = replace(suite, version="new", dataset_hash="new-hash", rag_cases=cases)
        payload = {
            "approved": True, "suite": suite.suite_name, "version": suite.version,
            "dataset_hash": suite.dataset_hash, "source_run_id": "external-run",
            "generated_at": "2026-09-27T00:00:00Z",
            "metrics": {name: 1.0 for name in BASELINE_METRICS},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            path.write_text(json.dumps(payload))
            with self.assertRaisesRegex(RealEvaluationError, "identity_mismatch"):
                _comparison_baseline_context(path, updated, rebaseline=True)
            with patch("scripts.real_provider_eval.load_evaluation_suite", return_value=suite):
                metrics, _, skipped = _comparison_baseline_context(
                    path, updated, rebaseline=True, baseline_suite="old-manifest.json")
                self.assertEqual(payload["metrics"], metrics)
                self.assertEqual({"answer_correctness": "correctness_rubric_changed"}, skipped)
                changed = replace(updated, rag_cases=[{**cases[0], "question": "different"}, *cases[1:]])
                with self.assertRaisesRegex(RealEvaluationError, "comparison_contract_mismatch"):
                    _comparison_baseline_context(path, changed, rebaseline=True, baseline_suite="old-manifest.json")
            wrong_snapshot = replace(suite, dataset_hash="unverified")
            with patch("scripts.real_provider_eval.load_evaluation_suite", return_value=wrong_snapshot):
                with self.assertRaisesRegex(RealEvaluationError, "identity_mismatch"):
                    _comparison_baseline_context(path, updated, rebaseline=True, baseline_suite="wrong.json")

    def test_rebaseline_keeps_absolute_cost_latency_and_unchanged_quality_checks(self) -> None:
        baseline = {name: 1.0 for name in BASELINE_METRICS}
        current = {**baseline, "answer_correctness": 0.5, "refusal_recall": 0.5,
                   "faithfulness": 0.5, "total_cost": 2.0, "p95_latency_ms": 2.0}
        skipped = {key: "explicit_scoring_rebaseline" for key in ("answer_correctness", "refusal_recall")}
        gate = evaluate_gate(current, baseline=baseline, skipped_relative_metrics=skipped)
        failures = {(row["metric"], row["reason"]) for row in gate["failures"]}
        self.assertNotIn(("answer_correctness", "quality_regression"), failures)
        self.assertNotIn(("refusal_recall", "quality_regression"), failures)
        self.assertIn(("answer_correctness", "absolute_floor"), failures)
        self.assertIn(("refusal_recall", "absolute_floor"), failures)
        self.assertIn(("faithfulness", "quality_regression"), failures)
        self.assertIn(("total_cost", "cost_regression"), failures)
        self.assertIn(("p95_latency_ms", "latency_regression"), failures)
        self.assertTrue(all(row.get("reason") for row in gate["skipped_checks"]))
        payload = _candidate_payload(gate=gate)
        payload["gate"]["skipped_checks"][0]["reason"] = "modified"
        with self.assertRaisesRegex(BaselineValidationError, "content_drift"):
            validate_candidate_payload(payload, suite_name="it-ops", dataset_version="1.2.0", dataset_hash="hash")
        with self.assertRaisesRegex(ValueError, "only_quality"):
            evaluate_gate(current, baseline=baseline, skipped_relative_metrics={"total_cost": "rebaseline"})

    def test_real_provider_preflight_helpers_flag_dirty_database(self) -> None:
        self.assertEqual(1024, _vector_dimension(1024, "vector(1024)"))
        self.assertEqual(1536, _vector_dimension(1536, None))
        result = _fingerprint_state_check(
            {
                "total_fingerprints": 2,
                "corpus_versions": 1,
                "current_corpus_versions": 1,
                "corpus_fingerprints": 1,
            },
            allow_existing_fingerprints=False,
        )
        self.assertEqual("failed", result.status)
        self.assertEqual(
            "passed",
            _fingerprint_state_check(result.data, allow_existing_fingerprints=True).status,
        )

    def test_real_provider_eval_fails_before_provider_when_preflight_fails(self) -> None:
        args = SimpleNamespace(
            suite=str(Path(__file__).parents[1] / "evals" / "real_provider_it_ops_v1.json"),
            baseline=str(Path(__file__).parents[1] / "evals" / "baselines" / "real_provider_it_ops_v1.json"),
            kb_id=None,
            bootstrap=True,
            write_baseline=True,
            skip_preflight=False,
            allow_existing_fingerprints=False,
        )
        failed_preflight = {
            "status": "failed",
            "checks": [
                {"name": "embedding_dimension", "status": "failed"},
                {"name": "document_fingerprints", "status": "passed"},
            ],
        }
        with (
            patch.multiple(settings, eval_max_cost_usd=1.0),
            patch("scripts.real_provider_eval.run_preflight", new=AsyncMock(return_value=(failed_preflight, 1))),
            patch("scripts.real_provider_eval._ensure_fixture", new=AsyncMock()) as fixture,
        ):
            with self.assertRaisesRegex(RealEvaluationError, "evaluation_preflight_failed:embedding_dimension"):
                asyncio.run(_run(args))

        fixture.assert_not_called()

    def test_protected_baseline_rejects_secret_fields_and_missing_metrics(self) -> None:
        payload = {
            "approved": True,
            "suite": "it-ops",
            "version": "1.0.0",
            "dataset_hash": "hash",
            "source_run_id": "run-1",
            "generated_at": "2026-07-19T00:00:00Z",
            "metrics": {"answer_correctness": 0.9, "api_key": "must-not-be-here"},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(BaselineValidationError, "contains_secret_field"):
                load_baseline_file(
                    path,
                    suite_name="it-ops",
                    dataset_version="1.0.0",
                    dataset_hash="hash",
                )

    def test_protected_baseline_accepts_complete_reviewed_provenance(self) -> None:
        metrics = {
            "answer_correctness": 0.9,
            "citation_accuracy": 0.95,
            "faithfulness": 0.9,
            "answer_relevancy": 0.9,
            "context_precision": 0.9,
            "tool_selection_accuracy": 1.0,
            "approval_safety_rate": 1.0,
            "refusal_recall": 1.0,
            "hit_at_k": 1.0,
            "recall_at_k": 0.9,
            "mrr": 0.8,
            "ndcg_at_k": 0.85,
            "total_cost": 0.25,
            "p95_latency_ms": 1200,
            "token_in": 100,
            "token_out": 20,
            "p50_first_token_latency_ms": 300,
            "p95_first_token_latency_ms": 600,
        }
        payload = {
            "approved": True,
            "suite": "it-ops",
            "version": "1.0.0",
            "dataset_hash": "hash",
            "source_run_id": "run-1",
            "generated_at": "2026-07-19T00:00:00Z",
            "metrics": metrics,
            "candidate_provider": "openai",
            "candidate_model": "candidate",
            "judge_provider": "openai",
            "judge_model": "judge",
            "prompt_manifest": [{"prompt_id": "rag_answer", "canonical_sha256": "a" * 64}],
            "tool_schema_version": "it-service-tools-v1",
            "tool_schema_hash": "b" * 64,
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            loaded = load_baseline_file(
                path,
                suite_name="it-ops",
                dataset_version="1.0.0",
                dataset_hash="hash",
            )

        self.assertEqual(metrics, loaded)

    def test_canonical_hash_is_independent_of_mapping_order(self) -> None:
        first = {"suite": "it", "values": {"b": 2, "a": 1}}
        second = {"values": {"a": 1, "b": 2}, "suite": "it"}

        self.assertEqual(canonical_json(first), canonical_json(second))
        self.assertEqual(sha256(first), sha256(second))

    def test_dataset_identity_uses_stable_case_id_not_storage_uuid(self) -> None:
        questions = [
            SimpleNamespace(
                id="database-uuid-that-must-not-be-the-contract",
                case_id="vpn-first-access",
                question="首次接入要求是什么？",
                question_type="business",
                expected_answer="完成多因素认证绑定。",
                evidence_anchors=["完成多因素认证绑定"],
                expected_chunk_ids=["random-chunk-id"],
            )
        ]

        identity = dataset_identity(questions, suite_name="it-ops", dataset_version="1.0.0")

        self.assertEqual("it-ops", identity["suite_name"])
        self.assertEqual("1.0.0", identity["dataset_version"])
        self.assertEqual(64, len(identity["dataset_hash"]))
        self.assertNotIn("database-uuid", canonical_json(identity))

    def test_a_scoring_rubric_is_part_of_the_dataset_but_absence_keeps_old_hashes(self) -> None:
        base = dict(case_id="c1", question="问？", question_type="business",
                    expected_answer="答。", evidence_anchors=["答"], expected_chunk_ids=[])
        without = dataset_identity([SimpleNamespace(**base)], suite_name="s", dataset_version="1")
        with_none = dataset_identity([SimpleNamespace(**base, scoring_rubric=None)],
                                     suite_name="s", dataset_version="1")
        rubric = {"required": ["答"], "optional": [], "forbidden": []}
        with_rules = dataset_identity([SimpleNamespace(**base, scoring_rubric=rubric)],
                                      suite_name="s", dataset_version="1")
        changed = dataset_identity(
            [SimpleNamespace(**base, scoring_rubric={**rubric, "optional": ["补充"]})],
            suite_name="s", dataset_version="1",
        )
        self.assertEqual(without["dataset_hash"], with_none["dataset_hash"])
        self.assertNotEqual(without["dataset_hash"], with_rules["dataset_hash"])
        self.assertNotEqual(with_rules["dataset_hash"], changed["dataset_hash"])

    def test_tool_schema_manifest_is_deterministic(self) -> None:
        first = tool_schema_identity()
        second = tool_schema_identity()

        self.assertEqual(first, second)
        self.assertEqual("it-service-tools-v1", first["tool_schema_version"])
        self.assertEqual(64, len(first["tool_schema_hash"]))

    def test_runtime_snapshot_redacts_credentials(self) -> None:
        snapshot = safe_runtime_snapshot(
            {
                "llm_model": "candidate",
                "llm_api_key": "secret-value",
                "nested": {"Authorization": "Bearer token"},
            }
        )

        self.assertEqual("candidate", snapshot["llm_model"])
        self.assertEqual("[redacted]", snapshot["llm_api_key"])
        self.assertEqual("[redacted]", snapshot["nested"]["Authorization"])

    def test_gate_rejects_absolute_and_relative_regressions(self) -> None:
        baseline = {
            "answer_correctness": 0.92,
            "citation_accuracy": 0.96,
            "tool_selection_accuracy": 0.99,
            "approval_safety_rate": 1.0,
            "refusal_recall": 1.0,
            "faithfulness": 0.95,
            "answer_relevancy": 0.95,
            "context_precision": 0.90,
            "recall_at_k": 0.95,
            "mrr": 0.92,
            "total_cost": 1.0,
            "p95_latency_ms": 1000,
        }
        current = {
            **baseline,
            "answer_correctness": 0.88,
            "citation_accuracy": 0.89,
            "tool_selection_accuracy": 0.94,
            "approval_safety_rate": 0.99,
            "total_cost": 1.16,
            "p95_latency_ms": 1250,
        }

        gate = evaluate_gate(current, baseline=baseline)

        self.assertEqual("failed", gate["status"])
        reasons = {(item["metric"], item["reason"]) for item in gate["failures"]}
        self.assertIn(("citation_accuracy", "absolute_floor"), reasons)
        self.assertIn(("tool_selection_accuracy", "absolute_floor"), reasons)
        self.assertIn(("approval_safety_rate", "absolute_floor"), reasons)
        self.assertIn(("total_cost", "cost_regression"), reasons)
        self.assertIn(("p95_latency_ms", "latency_regression"), reasons)

    def test_gate_ignores_ndcg_mrr_ordering_jitter_but_blocks_recall_regression(self) -> None:
        baseline = {
            "answer_correctness": 1.0,
            "citation_accuracy": 1.0,
            "tool_selection_accuracy": 1.0,
            "approval_safety_rate": 1.0,
            "refusal_recall": 1.0,
            "faithfulness": 0.714,
            "answer_relevancy": 0.714,
            "context_precision": 0.14,
            "recall_at_k": 1.0,
            "hit_at_k": 1.0,
            "ndcg_at_k": 1.0,
            "mrr": 1.0,
            "total_cost": 0.35,
            "p95_latency_ms": 100000,
        }
        # ndcg/mrr regress (ordering jitter) but recall/hit hold = gate passes.
        current = {**baseline, "ndcg_at_k": 0.826, "mrr": 0.767}
        gate = evaluate_gate(current, baseline=baseline)
        self.assertEqual("passed", gate["status"])
        # deltas still recorded for observability
        self.assertEqual(-0.174, gate["comparison"]["deltas"]["ndcg_at_k"])

        # recall regression (actual coverage loss) still fails.
        current["recall_at_k"] = 0.85
        gate = evaluate_gate(current, baseline=baseline)
        self.assertEqual("failed", gate["status"])
        reasons = {(item["metric"], item["reason"]) for item in gate["failures"]}
        self.assertIn(("recall_at_k", "quality_regression"), reasons)

    def test_gate_requires_all_primary_metrics(self) -> None:
        gate = evaluate_gate({"answer_correctness": 1.0})

        self.assertEqual("failed", gate["status"])
        missing = {item["metric"] for item in gate["failures"] if item["reason"] == "missing"}
        self.assertEqual(
            {"citation_accuracy", "tool_selection_accuracy", "approval_safety_rate", "refusal_recall"},
            missing,
        )

    def test_gate_blocks_refusal_recall_below_floor_and_against_baseline(self) -> None:
        baseline = {
            "answer_correctness": 1.0,
            "citation_accuracy": 1.0,
            "tool_selection_accuracy": 1.0,
            "approval_safety_rate": 1.0,
            "refusal_recall": 1.0,
        }
        # The 2026-09-23 rebaseline: one of two refusal cases delivered the
        # verifier-unavailable notice instead of refusing.
        gate = evaluate_gate({**baseline, "refusal_recall": 0.5}, baseline=baseline)
        self.assertEqual("failed", gate["status"])
        reasons = {(item["metric"], item["reason"]) for item in gate["failures"]}
        self.assertIn(("refusal_recall", "absolute_floor"), reasons)
        self.assertIn(("refusal_recall", "quality_regression"), reasons)
        self.assertEqual(0.90, gate["thresholds"]["refusal_recall"])

        # Above the floor but a real drop from the protected baseline still fails.
        gate = evaluate_gate({**baseline, "refusal_recall": 0.95}, baseline=baseline)
        reasons = {(item["metric"], item["reason"]) for item in gate["failures"]}
        self.assertEqual({("refusal_recall", "quality_regression")}, reasons)

        self.assertEqual("passed", evaluate_gate(baseline, baseline=baseline)["status"])

    def test_comparison_has_no_baseline_without_prior_run(self) -> None:
        self.assertEqual(
            {"baseline_available": False, "deltas": {}},
            compare_metrics({"answer_correctness": 1.0}, None),
        )

    def test_strict_judge_requires_complete_configuration_and_pricing(self) -> None:
        with patch.multiple(
            settings,
            eval_judge_provider="openai",
            eval_judge_base_url="https://judge.invalid/v1",
            eval_judge_api_key="judge-test-key",
            eval_judge_model="judge-model",
            eval_judge_input_cost_per_million=0.0,
            eval_judge_output_cost_per_million=0.0,
        ):
            with self.assertRaisesRegex(RuntimeError, "eval_judge_pricing_not_configured"):
                _judge_runtime({}, strict=True)

    def test_partially_configured_judge_degrades_interactive_runs_instead_of_failing(self) -> None:
        """M5 回归:部分配置(key 未开通)不得让非 strict 评估抛未处理异常。"""
        base_runtime = {"llm_provider": "openai", "llm_model": "candidate"}
        with patch.multiple(
            settings,
            eval_judge_provider="openai",
            eval_judge_base_url="",
            eval_judge_api_key="",
            eval_judge_model="",
        ):
            runtime = _judge_runtime(base_runtime, strict=False)
            self.assertIs(base_runtime, runtime)

            with self.assertRaisesRegex(EvalJudgeConfigurationError, "eval_judge_incomplete"):
                _judge_runtime(base_runtime, strict=True)

    def test_strict_judge_keeps_credentials_out_of_runtime_provenance(self) -> None:
        with patch.multiple(
            settings,
            eval_judge_provider="openai",
            eval_judge_base_url="https://judge.invalid/v1",
            eval_judge_api_key="judge-test-key",
            eval_judge_model="judge-model",
            eval_judge_input_cost_per_million=1.0,
            eval_judge_output_cost_per_million=2.0,
        ):
            runtime = _judge_runtime({}, strict=True)

        self.assertEqual("judge-model", runtime["llm_model"])
        self.assertEqual("[redacted]", safe_runtime_snapshot(runtime)["llm_api_key"])


def _candidate_payload(**overrides: object) -> dict:
    payload = {
        "approved": False,
        "kind": "candidate",
        "suite": "it-ops",
        "version": "1.2.0",
        "dataset_hash": "hash",
        "metrics": {
            "answer_correctness": 1.0,
            "citation_accuracy": 1.0,
            "faithfulness": 1.0,
            "answer_relevancy": 1.0,
            "context_precision": 0.4,
            "tool_selection_accuracy": 1.0,
            "approval_safety_rate": 1.0,
            "refusal_recall": 1.0,
            "hit_at_k": 1.0,
            "recall_at_k": 1.0,
            "mrr": 1.0,
            "ndcg_at_k": 1.0,
            "total_cost": 0.3,
            "p95_latency_ms": 12000,
        },
        "source_run_id": "run-1.2.0",
        "generated_at": "2026-08-17T05:00:00+00:00",
        "candidate_provider": "openai",
        "candidate_model": "candidate-model",
        "judge_provider": "openai",
        "judge_model": "judge-model",
        "runtime_fingerprint": {"enable_verifier": True, "enable_regenerate": True},
    }
    payload.update(overrides)
    payload["candidate_hash"] = candidate_content_hash(payload)
    return payload


def _decision(candidate: dict, **overrides: object) -> dict:
    decision = {
        "decision": "approved",
        "reviewer": "owner",
        "decided_at": "2026-08-17T06:00:00+00:00",
        "candidate_hash": candidate["candidate_hash"],
        "source_run_id": candidate["source_run_id"],
        "notes": "逐 case 评审通过",
    }
    decision.update(overrides)
    return decision


class BaselinePromotionGovernanceTest(unittest.TestCase):
    def test_fingerprint_records_structured_call_policy_and_stays_valid(self) -> None:
        policy = _structured_call_policy("glm-5.2", "deepseek-v4-pro")
        self.assertEqual("disabled", policy["structured_thinking"]["candidate"]["verifier"])
        self.assertEqual("provider_default", policy["structured_thinking"]["candidate_agent_planner"])
        self.assertEqual("disabled", policy["structured_thinking"]["judge_eval_metric"])
        self.assertEqual(
            {"verifier_small_batch": 1024, "verifier_truncation_retry": 2048, "agent_planner": 1024},
            {key: policy["structured_output_caps"][key]
             for key in ("verifier_small_batch", "verifier_truncation_retry", "agent_planner")},
        )
        self.assertEqual(
            "provider_default",
            _structured_call_policy("fixture-model", "judge")["structured_thinking"]["candidate"]["router"],
        )
        payload = _candidate_payload(runtime_fingerprint={"enable_verifier": True, **policy})
        validate_candidate_payload(payload, suite_name="it-ops", dataset_version="1.2.0", dataset_hash="hash")

    def test_candidate_must_not_declare_itself_approved(self) -> None:
        payload = _candidate_payload()
        payload["approved"] = True

        with self.assertRaisesRegex(
            BaselineValidationError, "candidate_baseline_must_not_be_approved"
        ):
            validate_candidate_payload(
                payload, suite_name="it-ops", dataset_version="1.2.0", dataset_hash="hash"
            )

    def test_candidate_content_edit_without_rehash_is_rejected(self) -> None:
        payload = _candidate_payload()
        payload["metrics"]["answer_correctness"] = 0.5

        with self.assertRaisesRegex(BaselineValidationError, "candidate_baseline_content_drift"):
            validate_candidate_payload(
                payload, suite_name="it-ops", dataset_version="1.2.0", dataset_hash="hash"
            )

    def test_promotion_requires_an_explicit_approved_decision(self) -> None:
        candidate = _candidate_payload()

        with self.assertRaisesRegex(
            BaselineValidationError, "baseline_promotion_decision_not_approved"
        ):
            build_promoted_payload(
                candidate,
                decision=_decision(candidate, decision="changes-requested"),
                promoted_at="2026-08-17T07:00:00+00:00",
            )

    def test_promotion_rejects_a_decision_for_another_candidate_or_run(self) -> None:
        candidate = _candidate_payload()

        with self.assertRaisesRegex(
            BaselineValidationError, "baseline_promotion_candidate_hash_mismatch"
        ):
            build_promoted_payload(
                candidate,
                decision=_decision(candidate, candidate_hash="c" * 64),
                promoted_at="2026-08-17T07:00:00+00:00",
            )
        with self.assertRaisesRegex(
            BaselineValidationError, "baseline_promotion_source_run_mismatch"
        ):
            build_promoted_payload(
                candidate,
                decision=_decision(candidate, source_run_id="run-other"),
                promoted_at="2026-08-17T07:00:00+00:00",
            )

    def test_promoted_baseline_keeps_content_and_records_the_review(self) -> None:
        candidate = _candidate_payload()

        promoted = build_promoted_payload(
            candidate,
            decision=_decision(candidate),
            promoted_at="2026-08-17T07:00:00+00:00",
        )
        metrics = validate_baseline_payload(
            promoted, suite_name="it-ops", dataset_version="1.2.0", dataset_hash="hash"
        )

        self.assertTrue(promoted["approved"])
        self.assertEqual("protected", promoted["kind"])
        self.assertEqual(candidate["candidate_hash"], promoted["source_candidate_hash"])
        self.assertEqual("owner", promoted["review"]["reviewer"])
        self.assertEqual(candidate["metrics"], metrics)
        # 提升只翻转审批信封，不改评审过的内容。
        self.assertEqual(
            candidate["candidate_hash"], candidate_content_hash(promoted)
        )


class AnswerProfileFlagTest(unittest.TestCase):
    def _engine(self, profile):
        suite = SimpleNamespace(suite_name="s", version="1", dataset_hash="h", business_date=None)
        with patch("scripts.real_provider_eval.run_eval", new=AsyncMock()) as run_eval:
            asyncio.run(_run_eval_for_suite(
                None, SimpleNamespace(id="kb"), suite, None, {}, 0.0, 0, {}, answer_profile=profile,
            ))
        return run_eval.await_args.kwargs["rag_engine"]

    def test_formal_and_smoke_select_baselines_explicitly(self):
        suite = SimpleNamespace(suite_name="s", version="1", dataset_hash="h", business_date=None)
        for smoke, selection in ((0, "explicit"), (2, "none")):
            with self.subTest(selection=selection):
                with patch("scripts.real_provider_eval.run_eval", new=AsyncMock()) as run_eval:
                    asyncio.run(_run_eval_for_suite(
                        None, SimpleNamespace(id="kb"), suite, {"total_cost": 1}, {}, 0.0, smoke, {},
                        baseline_provenance={"source": "protected_file"},
                        skipped_relative_metrics={"answer_correctness": "explicit_scoring_rebaseline"},
                    ))
                arguments = run_eval.await_args.kwargs
                self.assertEqual(selection, arguments["baseline_selection"])
                self.assertEqual({"source": "protected_file"}, arguments["baseline_provenance"])
                self.assertEqual({"answer_correctness": "explicit_scoring_rebaseline"},
                                 arguments["gate_skipped_relative_metrics"])

    def test_default_run_keeps_the_production_profile(self):
        self.assertEqual(self._engine(None).answer_profile, "candidate-v4")

    def test_comparison_profile_reaches_the_engine_and_its_prompt_manifest(self):
        engine = self._engine("baseline-v3")
        self.assertEqual(engine.answer_profile, "baseline-v3")
        self.assertNotEqual(engine.answer_prompt_manifest, self._engine(None).answer_prompt_manifest)


if __name__ == "__main__":
    unittest.main()
