"""R-01/R-02: unknown Judges, factual refusals and traceable denominators."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.rag.eval_metrics import (
    answer_relevancy,
    citation_accuracy,
    citation_support_accuracy,
    context_precision,
    faithfulness,
    metric_observations,
)


@pytest.mark.asyncio
async def test_refusal_notice_is_not_factual_but_legacy_score_is_retained():
    diagnostics = {}
    with patch("app.rag.eval_metrics._judge", new=AsyncMock(return_value=False)):
        raw = await faithfulness(
            "未在知识库中找到与问题相关的内容，无法基于知识库回答。", "", diagnostics=diagnostics,
        )
    assert raw == 0.0
    assert diagnostics["factual_score"] is None
    assert diagnostics["factual_claims"] == 0
    assert diagnostics["refusal_notice_claims"] == 1


@pytest.mark.asyncio
async def test_refusal_does_not_hide_an_unsupported_fact_or_business_negation():
    diagnostics = {}
    with patch("app.rag.eval_metrics._judge", new=AsyncMock(side_effect=[False, False, True])):
        raw = await faithfulness(
            "无法回答。VPN 地址是 invented.example。未满五年不能申请报废。", "证据", diagnostics=diagnostics,
        )
    assert raw == pytest.approx(1 / 3)
    assert diagnostics["factual_claims"] == 2
    assert diagnostics["factual_score"] == 0.5


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["not json", "[]", '{"verdict":1}', '{"x":false}'])
async def test_unscored_binary_metrics_remain_unknown(response):
    judge = SimpleNamespace(generate=AsyncMock(return_value=SimpleNamespace(content=response)))
    candidate = SimpleNamespace(chunk_id="c1", content="一条事实")
    with patch("app.rag.eval_metrics.get_llm", return_value=judge):
        assert await faithfulness("一条事实。", "上下文") is None
        assert await answer_relevancy("问题", "回答") is None
        assert await context_precision("问题", [candidate], None) is None
        assert await citation_accuracy("问题", [candidate], None) is None
        assert await citation_support_accuracy("一条事实[1]。", [candidate]) is None


def test_quality_denominators_keep_unknowns_and_generation_failures_visible():
    rows = [
        {"generated_answer": "无法回答。", "expected_refusal": True, "predicted_refusal": True,
         "answer_correctness": 1.0, "faithfulness": 0.0, "faithfulness_factual": None},
        {"generated_answer": "事实。", "expected_refusal": False, "predicted_refusal": None,
         "answer_correctness": None, "faithfulness": None, "faithfulness_factual": None},
        {"generated_answer": "无据事实。", "expected_refusal": True, "predicted_refusal": False,
         "answer_correctness": 0.0, "faithfulness": 0.0, "faithfulness_factual": 0.0},
    ]
    report = metric_observations(rows, planned_cases=4)
    assert report["planned_cases"] == 4
    assert report["generation_completed"] == 3
    assert report["generation_completion_rate"] == 0.75
    assert report["metrics"]["answer_correctness"] == {
        "value": 0.5, "scored": 2, "unscored": 2, "coverage": 0.5,
    }
    assert report["outcomes"]["semantic_refusal_unknown"] == 1
    assert report["outcomes"]["correct_refusal"] == 1
    assert report["outcomes"]["missed_refusal"] == 1
    assert report["faithfulness_groups"]["expected_refusal"]["legacy_scored"] == 2
    assert report["faithfulness_groups"]["expected_refusal"]["factual_scored"] == 1


def test_metric_contract_is_part_of_provenance():
    from app.evaluation.provenance import prompt_manifest
    from app.rag.eval_metrics import METRIC_CONTRACT_VERSION

    entry = next(row for row in prompt_manifest() if row["prompt_id"] == "eval_metric_contract")
    assert entry["semantic_version"] == METRIC_CONTRACT_VERSION


def test_category_refusal_unknown_is_not_counted_as_normal_answer():
    from scripts.real_provider_eval import _category_metrics

    suite = SimpleNamespace(rag_cases=[
        {"case_id": "a", "question": "可答", "category": "same", "expected_outcome": "answer"},
        {"case_id": "b", "question": "拒答", "category": "same", "expected_outcome": "refusal"},
    ])
    report = _category_metrics(suite, [
        {"question": "可答", "predicted_refusal": None},
        {"question": "拒答", "predicted_refusal": True},
    ])["same"]
    assert report["refusal_agreement"] == 1.0
    assert report["refusal_agreement_scored"] == 1
    assert report["refusal_agreement_coverage"] == 0.5


def test_markdown_export_preserves_planned_denominator_and_latency_meaning(tmp_path):
    from scripts.real_provider_eval import _write_markdown

    observations = metric_observations([
        {"generated_answer": "回答", "answer_correctness": 1.0},
    ], planned_cases=3)
    path = tmp_path / "report.md"
    _write_markdown(path, {
        "status": "failed", "generated_at": "2026-10-26", "cases": [],
        "metric_observations": observations,
    })
    text = path.read_text()
    assert '"planned_cases": 3' in text
    assert '"unscored": 2' in text
    assert "generation_and_offline_scoring" in text
    assert "complete_delivered_answer" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,context,question,verdict", [
    ("必须启用MFA。", "VPN登录必须启用MFA。", "VPN登录必须启用什么？", True),
    ("应使用多因素身份验证。", "远程访问须采用多因素认证。", "远程访问怎样认证？", True),
    ("无需启用MFA。", "VPN登录必须启用MFA。", "VPN登录有什么要求？", False),
    ("地址是invented.example。", "VPN登录必须启用MFA。", "VPN地址是什么？", False),
    ("必须启用MFA。", "VPN登录必须启用MFA；CRM只需密码。", "CRM登录有什么要求？", False),
])
async def test_entailment_protocol_preserves_question_but_does_not_override_judge(
    answer, context, question, verdict,
):
    """Verify scorer transport/aggregation; canned labels do not prove model quality."""
    import json
    from app.rag.eval_metrics import EVIDENCE_SUPPORT_RULE

    async def generate(messages, **kwargs):
        assert EVIDENCE_SUPPORT_RULE in messages[0]["content"]
        assert "不要求逐字相同" in messages[0]["content"]
        assert "不能作为事实证据" in messages[0]["content"]
        assert "实体、时间、条件、数量和肯定/否定" in messages[0]["content"]
        assert f"问题（仅用于消解指代，不作事实证据）:{question}" in messages[1]["content"]
        assert f"证据:{context}" in messages[1]["content"]
        return SimpleNamespace(content=json.dumps({"verdict": verdict}))

    model = SimpleNamespace(generate=AsyncMock(side_effect=generate))
    diagnostics = {}
    with patch("app.rag.eval_metrics.get_llm", return_value=model):
        score = await faithfulness(answer, context, question=question, diagnostics=diagnostics)
    assert score == float(verdict)
    assert diagnostics["factual_score"] == float(verdict)
    assert model.generate.await_count == len(answer.split("。")) - 1


def test_evidence_prompt_wording_is_bound_to_manifest():
    from app.evaluation.provenance import prompt_manifest
    from app.rag import eval_metrics

    original = next(row for row in prompt_manifest() if row["prompt_id"] == "eval_evidence_judge")
    assert original["semantic_version"] == "evidence-support/v2"
    with patch.object(eval_metrics, "EVIDENCE_SUPPORT_RULE", "altered entailment instruction"):
        changed = next(row for row in prompt_manifest() if row["prompt_id"] == "eval_evidence_judge")
    assert original["canonical_sha256"] != changed["canonical_sha256"]


def test_changed_entailment_prompt_keeps_old_scores_but_requires_rebaseline(tmp_path):
    import json
    from pathlib import Path
    from app.evaluation.baseline import BASELINE_METRICS
    from app.evaluation.suite import load_evaluation_suite
    from scripts.real_provider_eval import (
        RealEvaluationError, _comparison_baseline_context, _comparison_contract, _scoring_contract,
    )

    suite = load_evaluation_suite(Path(__file__).parents[1] / "evals/real_provider_it_ops_v1.json")
    old_scoring = {**_scoring_contract(), "evidence_judge_prompt_version": "evidence-support/v1",
                   "evidence_judge_prompt_sha256": "0" * 64}
    payload = {
        "approved": True, "suite": suite.suite_name, "version": suite.version,
        "dataset_hash": suite.dataset_hash, "source_run_id": "older-prompt-run",
        "generated_at": "2026-10-25T00:00:00Z",
        "metrics": {name: 1.0 for name in BASELINE_METRICS},
        "scoring_contract": old_scoring, "comparison_contract": _comparison_contract(suite),
    }
    file = tmp_path / "baseline.json"
    file.write_text(json.dumps(payload))
    original = file.read_bytes()
    with pytest.raises(RealEvaluationError, match="scoring_contract_mismatch"):
        _comparison_baseline_context(file, suite)
    metrics, _, skipped = _comparison_baseline_context(file, suite, rebaseline=True)
    assert metrics == payload["metrics"]
    assert skipped["faithfulness"] == "evidence_judge_prompt_changed"
    assert skipped["citation_accuracy"] == "evidence_judge_prompt_changed"
    assert "context_precision" not in skipped
    assert file.read_bytes() == original


@pytest.mark.parametrize("change,metric,may_skip", [
    ("same", "answer_correctness", False),
    ("same", "refusal_recall", False),
    ("evidence", "answer_correctness", False),
    ("evidence", "refusal_recall", False),
    ("evidence", "faithfulness", True),
    ("evidence", "citation_accuracy", True),
    ("joint", "answer_correctness", True),
    ("joint", "refusal_recall", True),
    ("joint", "faithfulness", False),
    ("correctness_algorithm", "answer_correctness", True),
    ("correctness_algorithm", "refusal_recall", False),
    ("refusal_algorithm", "refusal_recall", True),
    ("unproven", "answer_correctness", False),
    ("unproven", "refusal_recall", False),
    ("legacy_joint_scope", "answer_correctness", False),
    ("legacy_joint_scope", "refusal_recall", False),
])
def test_rebaseline_only_skips_proven_changed_metrics(tmp_path, change, metric, may_skip):
    import json
    from pathlib import Path
    from app.evaluation.baseline import BASELINE_METRICS
    from app.evaluation.provenance import evaluate_gate
    from app.evaluation.suite import load_evaluation_suite
    from scripts.real_provider_eval import _comparison_baseline_context, _comparison_contract, _scoring_contract

    suite = load_evaluation_suite(Path(__file__).parents[1] / "evals/real_provider_it_ops_v1.json")
    old = _scoring_contract()
    if change == "evidence":
        old["evidence_judge_prompt_sha256"] = "0" * 64
    elif change == "joint":
        old["joint_judge_prompt_sha256"] = "0" * 64
    elif change == "correctness_algorithm":
        old["answer_correctness"] = "older_correctness_algorithm"
    elif change == "refusal_algorithm":
        old["refusal_recall"] = "older_refusal_algorithm"
    elif change == "legacy_joint_scope":
        old.pop("joint_judge_prompt_scope", None)
        old["joint_judge_prompt_sha256"] = "0" * 64
    elif change == "unproven":
        old = {}
    payload = {
        "approved": True, "suite": suite.suite_name, "version": suite.version,
        "dataset_hash": suite.dataset_hash, "source_run_id": "trusted-baseline-run",
        "generated_at": "2026-10-25T00:00:00Z",
        "metrics": {name: 1.0 for name in BASELINE_METRICS},
        "scoring_contract": old, "comparison_contract": _comparison_contract(suite),
    }
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(payload))
    before = path.read_bytes()
    baseline, _, skipped = _comparison_baseline_context(path, suite, rebaseline=True)
    current = {**baseline, metric: 0.95}
    gate = evaluate_gate(current, baseline=baseline, skipped_relative_metrics=skipped)
    assert (metric in skipped) is may_skip
    assert gate["status"] == ("passed" if may_skip else "failed")
    assert bool([row for row in gate["failures"]
                 if row["metric"] == metric and row["reason"] == "quality_regression"]) is not may_skip
    assert path.read_bytes() == before


def test_binary_evidence_source_drift_does_not_change_joint_prompt_identity():
    import inspect
    from app.evaluation.provenance import prompt_manifest
    from app.rag import eval_metrics

    original = {row["prompt_id"]: row["canonical_sha256"] for row in prompt_manifest()}
    getsource = inspect.getsource

    def changed(function):
        source = getsource(function)
        return source + "\n# evidence-only source change" if function is eval_metrics._scorer_messages else source

    with patch("app.evaluation.provenance.inspect.getsource", side_effect=changed):
        current = {row["prompt_id"]: row["canonical_sha256"] for row in prompt_manifest()}
    assert current["eval_evidence_judge"] != original["eval_evidence_judge"]
    assert current["eval_judge"] == original["eval_judge"]
