from types import SimpleNamespace
from app.evaluation.acceptance import acceptance_report
from app.evaluation.quality import case_quality


def make_task(role, kind, count, identity='same'):
    cases = [{'case_id': f'{role}-{kind}-{i}', 'question': f'{role} {kind} unique question {i}',
              **({'source_sample_id': f'sample-{kind}-{i}'} if role == 'online' else {})}
             for i in range(count)]
    quality = case_quality({'core_pass': True, 'risk_pass': True,
                           'dimensions': {'process': 100, 'result': 100, 'expression': 100}})
    return SimpleNamespace(id=f'{role}-{kind}', status='completed', kind=kind,
        config={'cases': cases, 'purpose': 'acceptance', 'runtime': {'candidate': identity},
                'evaluation_config': {'dataset_role': role}, 'git_sha': 'revision',
                'release_source_tree_sha256': 'source-tree'},
        results=[{'case_id': c['case_id'], 'quality': quality} for c in cases],
        summary={'quality': {'independent_judge': True}})


def report(tasks):
    selections = {t.id: {'random_case_ids': [c['case_id'] for c in t.config['cases'][:1]], 'focused_case_ids': []} for t in tasks}
    reviews = {t.id: {r['case_id']: r['quality'] for r in t.results[:1]} for t in tasks}
    return acceptance_report(tasks, selections=selections, reviews=reviews)


def test_four_groups_same_candidate_with_independent_online_cases():
    tasks = [make_task('core', 'rag', 10), make_task('core', 'agent', 10),
             make_task('online', 'rag', 80), make_task('online', 'agent', 20)]
    assert report(tasks)['status'] == 'passed'
    tasks[-1].config['runtime']['candidate'] = 'different'
    assert 'candidate_identity_mismatch' in report(tasks)['reasons']


def test_no_online_or_review_evidence_cannot_be_promoted():
    result = acceptance_report([make_task('core', 'rag', 10)])
    assert result['status'] == 'inconclusive'
    assert 'online_sample_minimum_not_met' in result['reasons']
    assert 'human_review_incomplete' in result['reasons']


def test_human_correction_is_used_without_overwriting_machine_result():
    task = make_task('core', 'rag', 1)
    corrected = case_quality({'core_pass': False, 'risk_pass': True,
                             'dimensions': {'process': 100, 'result': 0, 'expression': 100}})
    result = acceptance_report([task], reviews={task.id: {task.results[0]['case_id']: corrected}},
        selections={task.id: {'random_case_ids': [task.results[0]['case_id']]}})
    assert result['groups']['core:rag']['quality']['status'] == 'failed'
    assert task.results[0]['quality']['status'] == 'passed'
