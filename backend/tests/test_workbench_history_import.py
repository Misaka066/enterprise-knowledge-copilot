from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
import uuid

import pytest

from scripts.import_workbench_history import issue_payload, reconcile_issue


def fixture():
    original, candidate, regression, kb = [uuid.uuid4() for _ in range(4)]
    mapping = {key: uuid.uuid5(kb, str(key)) for key in (original, candidate, regression)}
    issue = SimpleNamespace(task_id=original, case_id="case-1", category="evaluation",
        status="resolved", note="original note", created_at=datetime.now(timezone.utc),
        fix={"candidate_task_id": str(candidate), "version": {"git_sha": "original"}},
        regression_task_id=regression)
    return issue, mapping, kb, candidate


def test_candidate_and_regression_references_are_mapped_with_source_preserved():
    issue, mapping, kb, candidate = fixture()
    expected = issue_payload(issue, mapping, kb)
    assert expected["fix"]["candidate_task_id"] == str(mapping[candidate])
    assert expected["fix"]["source_candidate_task_id"] == str(candidate)
    assert expected["regression_task_id"] == mapping[issue.regression_task_id]
    assert issue.fix["candidate_task_id"] == str(candidate)
    legacy = issue_payload(issue, mapping, kb, legacy=True)
    current = SimpleNamespace(**deepcopy(legacy))
    reconcile_issue(current, expected, legacy)
    assert current.fix == expected["fix"]
    reconcile_issue(current, expected, legacy)  # repeated import is a no-op


@pytest.mark.parametrize("field,value", [("note", "changed"), ("status", "open"), ("fix", {})])
def test_changed_issue_evidence_is_rejected_instead_of_overwritten(field, value):
    issue, mapping, kb, _ = fixture()
    expected = issue_payload(issue, mapping, kb)
    legacy = issue_payload(issue, mapping, kb, legacy=True)
    current = SimpleNamespace(**deepcopy(legacy))
    setattr(current, field, value)
    before = deepcopy(vars(current))
    with pytest.raises(RuntimeError, match="imported_issue_conflict"):
        reconcile_issue(current, expected, legacy)
    assert vars(current) == before


def test_missing_candidate_is_rejected():
    issue, mapping, kb, candidate = fixture()
    del mapping[candidate]
    with pytest.raises(RuntimeError, match="issue_candidate_not_imported"):
        issue_payload(issue, mapping, kb)
