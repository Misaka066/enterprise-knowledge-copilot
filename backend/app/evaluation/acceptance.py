"""同一候选的四组联合验收；缺真实来源、人工复核或实现身份均不宣布达标。"""
from app.evaluation.provenance import sha256
from app.evaluation.quality import aggregate_quality
from app.evaluation.resume_dataset import normalized_quote


def candidate_identity(config):
    profile = {k: v for k, v in config.get('evaluation_config', {}).items() if k != 'dataset_role'}
    return sha256({k: config.get(k) for k in ('runtime', 'judge_runtime', 'prompt_manifest',
        'tool_schema_identity', 'git_sha', 'release_image_digest', 'release_source_tree_sha256')} | {'scoring': profile})


def acceptance_report(tasks, *, reviews=None, selections=None, development_cases=(), conflicts=None):
    reviews, selections = reviews or {}, selections or {}
    reasons = []
    groups = {}
    identities = set()
    online_ids = set()
    online_counts = {'rag': 0, 'agent': 0}
    role_cases = {"core": [], "online": []}
    seen_questions = {'core': set(), 'online': set()}
    for task in tasks:
        config = task.config or {}
        role = config.get('evaluation_config', {}).get('dataset_role')
        if task.status != 'completed' or config.get('purpose') != 'acceptance' or config.get('mode') == 'replay':
            reasons.append('full_acceptance_task_required')
        if role not in seen_questions or task.kind not in {'rag', 'agent', 'mixed'}:
            reasons.append('invalid_acceptance_group')
            continue
        identities.add(candidate_identity(config))
        if not config.get('release_source_tree_sha256') or config.get('git_sha') in {None, '', 'unknown'}:
            reasons.append('implementation_identity_missing')
        overrides = reviews.get(str(task.id), {})
        results = [{**row, 'quality': overrides.get(str(row.get('case_id')), row.get('quality'))}
                   for row in task.results]
        quality = aggregate_quality(config.get('cases', []), results, config=config.get('evaluation_config'),
            default_kind=task.kind, independent=bool((task.summary.get('quality') or {}).get('independent_judge')))
        for kind, outcome in quality['groups'].items():
            group = f'{role}:{kind}'
            if group in groups:
                reasons.append('duplicate_acceptance_group')
            groups[group] = {'task_id': str(task.id), 'quality': outcome}
            if outcome['status'] != 'passed':
                reasons.append(f'{group}:{outcome["status"]}')
        for case in config.get('cases', []):
            role_cases[role].append(case)
            normalized = normalized_quote(case.get('question', ''))
            if normalized in seen_questions[role]:
                reasons.append('duplicate_acceptance_case')
            seen_questions[role].add(normalized)
            if role == 'online':
                source = case.get('source_sample_id')
                if not source or source in online_ids:
                    reasons.append('independent_online_source_required')
                else:
                    online_ids.add(source)
                    online_counts[case.get('kind', task.kind)] += 1
        selection = selections.get(str(task.id), {})
        required = set(selection.get('random_case_ids', [])) | set(selection.get('focused_case_ids', []))
        if not required or not required <= set(overrides):
            reasons.append('human_review_incomplete')
    expected = {'core:rag', 'core:agent', 'online:rag', 'online:agent'}
    missing = sorted(expected - set(groups))
    if missing:
        reasons.append('acceptance_groups_missing')
    if len(identities) != 1:
        reasons.append('candidate_identity_mismatch')
    from app.evaluation.eligibility import overlaps
    cross = overlaps(role_cases["online"], role_cases["core"])
    if cross:
        reasons.append("core_online_leakage")
    conflicts = conflicts if conflicts is not None else overlaps(
        role_cases["core"] + role_cases["online"], development_cases)
    if conflicts:
        reasons.append("development_acceptance_leakage")
    if len(online_ids) < 100 or min(online_counts.values()) < 20:
        reasons.append('online_sample_minimum_not_met')
    return {'status': 'passed' if not reasons else 'inconclusive', 'groups': groups,
            'conflicts': [*conflicts, *cross], 'missing_groups': missing, 'reasons': sorted(set(reasons)),
            'independent_online_cases': len(online_ids), 'online_counts': online_counts,
            'candidate_identity': next(iter(identities)) if len(identities) == 1 else None}
