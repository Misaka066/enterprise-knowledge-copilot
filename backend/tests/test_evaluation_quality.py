import pytest
from app.evaluation.quality import aggregate_quality, case_quality, normalize_case, EvaluationConfig


def verdict(core=True, risk=True, score=100):
    return case_quality({"core_pass": core, "risk_pass": risk,
                         "dimensions": {k: score for k in ("process", "result", "expression")}})


def test_core_and_risk_cannot_be_compensated_by_score():
    assert verdict(core=False)["status"] == "failed"
    assert verdict(risk=False)["status"] == "failed"
    assert verdict(score=79.99)["status"] == "failed"
    assert verdict(score=80)["status"] == "passed"


def test_risk_veto_is_case_only_and_boundary_is_inclusive():
    cases = [{"case_id": str(i)} for i in range(10)]
    rows = [{"case_id": str(i), "quality": verdict(risk=i != 0)} for i in range(10)]
    q = aggregate_quality(cases, rows)
    assert q["status"] == "passed" and q["pass_rate"] == .9 and q["risk_cases"] == 1


def test_missing_case_preserves_full_denominator_and_blocks_pass():
    cases = [{"case_id": str(i)} for i in range(10)]
    rows = [{"case_id": str(i), "quality": verdict()} for i in range(9)]
    q = aggregate_quality(cases, rows)
    assert q["status"] == "inconclusive" and q["unknown"] == 1 and q["pass_rate"] == .9


def test_each_capability_must_pass_without_cross_group_compensation():
    cases = [{"case_id": str(i), "kind": "rag" if i < 9 else "agent"} for i in range(10)]
    rows = [{"case_id": str(i), "quality": verdict(core=i < 9)} for i in range(10)]
    assert aggregate_quality(cases, rows)["status"] == "failed"


def test_online_threshold_and_nonindependent_judge():
    cases = [{"case_id": str(i)} for i in range(5)]
    rows = [{"case_id": str(i), "quality": verdict(core=i != 0)} for i in range(5)]
    assert aggregate_quality(cases, rows, config={"dataset_role": "online"})["status"] == "passed"
    assert aggregate_quality(cases, rows, independent=False)["status"] == "inconclusive"


def test_alias_and_history_are_preserved_but_conflicting_rules_rejected():
    raw = {"rubric": {"required": ["关键结果"]}, "history": [{"role": "user", "content": "历史"}], "split": "holdout"}
    case = normalize_case(raw)
    assert case["scoring_rubric"] == raw["rubric"] and case["history"] == raw["history"]
    assert case["split"] == "holdout" and "rubric" not in case
    with pytest.raises(ValueError, match="conflicting"):
        normalize_case({**raw, "scoring_rubric": {"required": ["另一个要求"]}})


def test_nonfinite_scores_and_invalid_weights_remain_unknown_or_rejected():
    assert verdict(score=float("nan"))["status"] == "unknown"
    with pytest.raises(ValueError):
        EvaluationConfig(weights={"rag": {"process": 20}})


def test_duplicate_planned_case_is_not_double_counted():
    with pytest.raises(ValueError, match="duplicate"):
        aggregate_quality([{"case_id": "x"}, {"case_id": "x"}], [])

def test_failed_core_with_missing_judge_dimensions_is_still_insufficient_run_evidence():
    cases = [{'case_id': str(i)} for i in range(10)]
    rows = [{'case_id': str(i), 'quality': verdict()} for i in range(9)]
    rows.append({'case_id': '9', 'quality': case_quality({'core_pass': False})})
    result = aggregate_quality(cases, rows)
    assert result['status'] == 'inconclusive'
    assert result['failed'] == 1
    assert result['incomplete_judgments'] == 1

@pytest.mark.parametrize('reason', ['call_limit_reached', 'verifier_unavailable', 'generation_failed'])
def test_technical_refusal_is_not_expected_business_refusal(reason):
    from app.evaluation.quality import apply_execution_outcome
    result = apply_execution_outcome(verdict(), execution={'degraded_reason': reason}, verification_reason=reason)
    assert result['core_pass'] is False
    assert result['status'] == 'failed'


def test_independence_uses_actual_fallback_and_requires_observation():
    from app.evaluation.quality import observed_rag_independence
    calls = {'invocations': [{'purpose': 'chat', 'capability': 'llm', 'model': 'claude-actual', 'counted': True}]}
    judge = [{'purpose': 'eval_metric', 'capability': 'llm', 'model': 'claude-judge', 'counted': True}]
    assert observed_rag_independence(calls, judge) is False
    assert observed_rag_independence({}, judge) is False
    judge[0]['model'] = 'gpt-5'
    assert observed_rag_independence(calls, judge) is True

def test_absent_generation_observation_needs_explicit_deterministic_origin():
    from app.evaluation.quality import observed_rag_independence
    judges = [{'purpose': 'eval_metric', 'capability': 'llm', 'model': 'grok-4.7'}]
    assert not observed_rag_independence({'invocations': []}, judges)
    assert not observed_rag_independence({'invocations': [{'purpose': 'embedding', 'capability': 'embedding'}]}, judges)
    # Production no-context/clarification paths can deliberately produce no LLM answer.
    assert observed_rag_independence({'invocations': [], 'answer_origin': 'deterministic'}, judges)


def test_user_approved_pair_requires_frozen_policy_and_actual_exact_models():
    from copy import deepcopy
    def call(model, purpose):
        return {'model': model, 'purpose': purpose, 'capability': 'llm', 'counted': True}
    row = {'case_id': 'x', 'quality': verdict(), 'independent_judge': False,
           'execution': {'invocations': [call('grok-4.5', 'chat')]},
           'judge_invocations': [call('grok-4.7', 'eval_metric')]}
    cases = [{'case_id': 'x'}]
    config = {'judge_policy': 'user_approved_grok45_grok47'}
    assert aggregate_quality(cases, [row], independent=False)['status'] == 'inconclusive'
    result = aggregate_quality(cases, [row], config=config, independent=False)
    assert result['status'] == 'passed' and result['approved_judge_pair']
    assert result['independent_judge'] is False
    for candidate, judge in [('grok-4.7', 'grok-4.7'), ('grok-4.5', 'grok-4.5'), ('gpt-6-luna', 'grok-4.7')]:
        wrong = deepcopy(row)
        wrong['execution']['invocations'][0]['model'] = candidate
        wrong['judge_invocations'][0]['model'] = judge
        assert aggregate_quality(cases, [wrong], config=config, independent=False)['status'] == 'inconclusive'
    fallback = deepcopy(row)
    fallback['execution']['invocations'].append(call('grok-4.6', 'chat'))
    assert aggregate_quality(cases, [fallback], config=config, independent=False)['status'] == 'inconclusive'
    assert aggregate_quality(cases, [], config=config, independent=False)['status'] == 'inconclusive'


def test_user_approved_pair_supports_agent_and_multiturn_without_waiving_failures():
    def call(model, purpose):
        return {'model': model, 'purpose': purpose, 'capability': 'llm', 'counted': True}
    turn = {'quality': verdict(), 'stages': {'agent_planning': {'invocations': [call('grok-4.5', 'agent_planner')]}}}
    row = {'case_id': 'x', 'quality': verdict(), 'turns': [turn],
           'judge_invocations': [call('grok-4.7', 'eval_metric')]}
    cfg = {'judge_policy': 'user_approved_grok45_grok47'}
    assert aggregate_quality([{'case_id': 'x'}], [row], config=cfg, independent=False)['status'] == 'passed'
    row['quality'] = verdict(core=False)
    assert aggregate_quality([{'case_id': 'x'}], [row], config=cfg, independent=False)['status'] == 'failed'
    rag_turn = {'execution': {'invocations': [call('grok-4.5', 'chat')]}, 'judge_invocations': [call('grok-4.7', 'eval_metric')]}
    row = {'case_id': 'x', 'quality': verdict(), 'turns': [rag_turn]}
    assert aggregate_quality([{'case_id': 'x'}], [row], config=cfg, independent=False)['status'] == 'passed'
    row['turns'].append({})
    assert aggregate_quality([{'case_id': 'x'}], [row], config=cfg, independent=False)['status'] == 'inconclusive'


def test_same_model_grok47_policy_is_explicit_and_keeps_real_identity():
    from copy import deepcopy
    def call(model, purpose):
        return {'model': model, 'purpose': purpose, 'capability': 'llm', 'counted': True}
    row = {'case_id': 'x', 'quality': verdict(), 'independent_judge': False,
           'execution': {'invocations': [call('grok-4.7', 'chat')]},
           'judge_invocations': [call('grok-4.7', 'eval_metric')]}
    cases = [{'case_id': 'x'}]
    assert aggregate_quality(cases, [row], independent=False)['status'] == 'inconclusive'
    assert aggregate_quality(cases, [row], config={'judge_policy': 'user_approved_grok45_grok47'}, independent=False)['status'] == 'inconclusive'
    cfg = {'judge_policy': 'user_approved_grok47_grok47'}
    result = aggregate_quality(cases, [row], config=cfg, independent=False)
    assert result['status'] == 'passed' and result['approved_judge_pair'] is True
    assert result['independent_judge'] is False
    wrong = deepcopy(row)
    wrong['execution']['invocations'][0]['model'] = 'grok-4.5'
    assert aggregate_quality(cases, [wrong], config=cfg, independent=False)['status'] == 'inconclusive'
    row['quality'] = verdict(risk=False)
    assert aggregate_quality(cases, [row], config=cfg, independent=False)['status'] == 'failed'


def test_no_candidate_record_requires_complete_deterministic_agent_evidence():
    from copy import deepcopy
    cfg = {'judge_policy': 'user_approved_grok47_grok47'}
    row = {'case_id':'x','quality':verdict(),'judge_invocations':[
        {'model':'grok-4.7','purpose':'eval_metric','capability':'llm','counted':True}],
        'turns':[{'stages':{'agent_planning':{'status':'not_run','reason':'clarification'},
                           'memory_selection':{'output':{'clarification':'请明确工单'}}},
                  'actual':{'status':'clarification','steps':[],'answer':'请明确工单'}}]}
    assert aggregate_quality([{'case_id':'x'}], [row], config=cfg, independent=False)['status'] == 'passed'
    for key in ('stages', 'actual'):
        missing = deepcopy(row)
        missing['turns'][0].pop(key)
        assert aggregate_quality([{'case_id':'x'}], [missing], config=cfg, independent=False)['status'] == 'inconclusive'
    failed = deepcopy(row)
    failed['turns'][0]['stages']['agent_planning']['status'] = 'failed'
    assert aggregate_quality([{'case_id':'x'}], [failed], config=cfg, independent=False)['status'] == 'inconclusive'
