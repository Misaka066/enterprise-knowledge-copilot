"""Versioned, anchor-backed business evaluation suite loading.

Two layouts are supported:

- ``single_corpus`` (the default): one Markdown corpus and quote-string anchors,
  e.g. ``real_provider_it_ops_v1.json``.
- ``multi_document``: a directory manifest listing many documents in several
  formats, split into ``dev`` and ``holdout``. Anchors name a suite document
  and a quote; the harness binds them to the ingested document at run time.
  One run covers one split, and the split is part of the dataset identity.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from app.evaluation.provenance import sha256


class EvaluationSuiteError(ValueError):
    pass


MULTI_DOCUMENT_LAYOUT = "multi_document"
SPLITS = ("dev", "holdout")
# Capabilities a case may require. Cases whose capability the runtime lacks are
# left out of the run and reported, never scored as failures.
CASE_CAPABILITIES = frozenset({"vision"})
_DOCUMENT_MIME_TYPES = {
    ".md": "text/markdown",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
}


@dataclass(frozen=True)
class SuiteDocument:
    document_id: str
    path: Path
    sha256: str
    mime_type: str
    title: str
    effective_from: str | None = None
    effective_until: str | None = None
    applicability_note: str | None = None
    supersedes: str | None = None
    # Capabilities needed to ingest the file at all (a scanned page needs OCR).
    requires: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvaluationSuite:
    path: Path
    suite_name: str
    version: str
    corpus_path: Path
    corpus_sha256: str
    rag_cases: list[dict[str, Any]]
    agent_cases: list[dict[str, Any]]
    dataset_hash: str
    split: str | None = None
    documents: tuple[SuiteDocument, ...] = ()
    business_date: str | None = None
    redaction_allowlist: dict[str, Any] | None = None

    @property
    def multi_document(self) -> bool:
        return bool(self.documents)


def _required_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EvaluationSuiteError(f"suite_invalid_{field}")
    return value.strip()


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationSuiteError("suite_manifest_unreadable") from exc
    if not isinstance(value, dict):
        raise EvaluationSuiteError("suite_manifest_not_object")
    return value


def _within(parent: Path, child: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


RUBRIC_KINDS = ("required", "optional", "forbidden")


def _scoring_rubric(value: Any) -> dict[str, list[str]] | None:
    """Scoring rules kept apart from the reference answer (optional per case)."""

    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != set(RUBRIC_KINDS):
        raise EvaluationSuiteError("suite_rag_scoring_rubric_invalid")
    rubric = {}
    for kind in RUBRIC_KINDS:
        points = value[kind]
        if not isinstance(points, list):
            raise EvaluationSuiteError("suite_rag_scoring_rubric_invalid")
        rubric[kind] = [_required_string(point, "rag_scoring_point") for point in points]
    if not rubric["required"]:
        raise EvaluationSuiteError("suite_rag_scoring_rubric_without_required_point")
    return rubric


def _validate_case(case: Any, *, kind: str) -> dict[str, Any]:
    if not isinstance(case, dict):
        raise EvaluationSuiteError(f"suite_{kind}_case_not_object")
    normalized = dict(case)
    normalized["case_id"] = _required_string(case.get("case_id"), f"{kind}_case_id")
    normalized["question"] = _required_string(case.get("question"), f"{kind}_question")
    if kind == "rag":
        normalized["expected_answer"] = _required_string(
            case.get("expected_answer"), "rag_expected_answer"
        )
        expected_outcome = str(case.get("expected_outcome", "answer")).strip().lower()
        if expected_outcome not in {"answer", "refusal"}:
            raise EvaluationSuiteError("suite_rag_expected_outcome_invalid")
        normalized["expected_outcome"] = expected_outcome
        if "scoring_rubric" in case:
            normalized["scoring_rubric"] = _scoring_rubric(case["scoring_rubric"])
        anchors = case.get("evidence_anchors")
        if expected_outcome == "answer" and (not isinstance(anchors, list) or not anchors):
            raise EvaluationSuiteError("suite_rag_evidence_anchors_missing")
        if anchors is None:
            anchors = []
        if not isinstance(anchors, list):
            raise EvaluationSuiteError("suite_rag_evidence_anchors_invalid")
        normalized["evidence_anchors"] = [
            _required_string(anchor, "rag_evidence_anchor") for anchor in anchors
        ]
    else:
        expected_tool = _required_string(case.get("expected_tool"), "agent_expected_tool")
        if expected_tool not in {
            "search_knowledge",
            "get_ticket",
            "create_ticket",
            "update_ticket",
        }:
            raise EvaluationSuiteError("suite_agent_tool_not_allowed")
        normalized["expected_tool"] = expected_tool
    return normalized


def _hash_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise EvaluationSuiteError("suite_document_unreadable") from exc


def _optional_date(value: Any, field: str) -> str | None:
    if value is None:
        return None
    text = _required_string(value, field)
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise EvaluationSuiteError(f"suite_invalid_{field}") from exc
    return text


def _suite_document(root: Path, raw: Any) -> tuple[str, SuiteDocument]:
    if not isinstance(raw, dict):
        raise EvaluationSuiteError("suite_document_not_object")
    document_id = _required_string(raw.get("document_id"), "document_id")
    split = _required_string(raw.get("split"), "document_split")
    if split not in SPLITS:
        raise EvaluationSuiteError("suite_document_split_invalid")
    path = (root / _required_string(raw.get("path"), "document_path")).resolve()
    if not _within(root, path):
        raise EvaluationSuiteError("suite_document_outside_suite_directory")
    mime_type = _DOCUMENT_MIME_TYPES.get(path.suffix.casefold())
    if mime_type is None:
        raise EvaluationSuiteError("suite_document_format_unsupported")
    expected = _required_string(raw.get("sha256"), "document_sha256").lower()
    if _hash_file(path) != expected:
        raise EvaluationSuiteError(f"suite_document_hash_mismatch:{document_id}")
    applicability = raw.get("applicability") or {}
    if not isinstance(applicability, dict):
        raise EvaluationSuiteError("suite_document_applicability_invalid")
    supersedes = applicability.get("supersedes")
    requires = raw.get("requires") or []
    if not isinstance(requires, list) or not set(requires) <= CASE_CAPABILITIES:
        raise EvaluationSuiteError("suite_document_requires_invalid")
    return split, SuiteDocument(
        document_id=document_id,
        path=path,
        sha256=expected,
        mime_type=mime_type,
        title=_required_string(raw.get("title"), "document_title"),
        effective_from=_optional_date(applicability.get("effective_from"), "effective_from"),
        effective_until=_optional_date(applicability.get("effective_until"), "effective_until"),
        applicability_note=applicability.get("note") or None,
        supersedes=_required_string(supersedes, "supersedes") if supersedes is not None else None,
        requires=tuple(sorted(requires)),
    )


def _multi_document_case(
    case: Any, *, split: str, document_ids: set[str], document_requires: dict[str, tuple[str, ...]]
) -> dict[str, Any]:
    if not isinstance(case, dict):
        raise EvaluationSuiteError("suite_rag_case_not_object")
    normalized = dict(case)
    normalized["case_id"] = _required_string(case.get("case_id"), "rag_case_id")
    normalized["question"] = _required_string(case.get("question"), "rag_question")
    normalized["expected_answer"] = _required_string(case.get("expected_answer"), "rag_expected_answer")
    normalized["category"] = _required_string(case.get("category"), "rag_category")
    if case.get("split") != split:
        raise EvaluationSuiteError("suite_rag_case_split_mismatch")
    outcome = str(case.get("expected_outcome", "answer")).strip().lower()
    if outcome not in {"answer", "refusal"}:
        raise EvaluationSuiteError("suite_rag_expected_outcome_invalid")
    normalized["expected_outcome"] = outcome
    if "scoring_rubric" in case:
        normalized["scoring_rubric"] = _scoring_rubric(case["scoring_rubric"])
    anchors = case.get("evidence_anchors") or []
    if not isinstance(anchors, list) or (outcome == "answer") != bool(anchors):
        # Answers need positive evidence; a refusal has none by definition.
        raise EvaluationSuiteError("suite_rag_evidence_anchors_invalid")
    normalized["evidence_anchors"] = []
    for anchor in anchors:
        if not isinstance(anchor, dict) or set(anchor) != {"document_id", "quote"}:
            raise EvaluationSuiteError("suite_rag_evidence_anchor_invalid")
        if anchor["document_id"] not in document_ids:
            raise EvaluationSuiteError(f"suite_rag_anchor_document_outside_split:{normalized['case_id']}")
        normalized["evidence_anchors"].append(
            {"document_id": anchor["document_id"],
             "quote": _required_string(anchor["quote"], "rag_evidence_anchor")}
        )
    requires = case.get("requires") or []
    if not isinstance(requires, list) or not set(requires) <= CASE_CAPABILITIES:
        raise EvaluationSuiteError("suite_rag_requires_invalid")
    normalized["requires"] = sorted(requires)
    for anchor in normalized["evidence_anchors"]:
        # Evidence in a file that cannot be ingested without a capability is
        # only reachable with that capability.
        if not set(document_requires[anchor["document_id"]]) <= set(requires):
            raise EvaluationSuiteError(f"suite_rag_case_requires_mismatch:{normalized['case_id']}")
    return normalized


def _load_multi_document(manifest_path: Path, raw: dict[str, Any], split: str | None) -> EvaluationSuite:
    if split not in SPLITS:
        raise EvaluationSuiteError("suite_split_required")
    root = manifest_path.parent
    suite_name = _required_string(raw.get("suite"), "suite")
    version = _required_string(raw.get("version"), "version")
    documents: list[SuiteDocument] = []
    seen: set[str] = set()
    for item in raw.get("documents") or []:
        document_split, document = _suite_document(root, item)
        if document.document_id in seen:
            raise EvaluationSuiteError("suite_document_id_not_unique")
        seen.add(document.document_id)
        if document_split == split:
            documents.append(document)
    if not documents:
        raise EvaluationSuiteError("suite_split_has_no_documents")
    document_ids = {document.document_id for document in documents}
    for document in documents:
        if document.supersedes is not None and document.supersedes not in document_ids:
            raise EvaluationSuiteError("suite_supersedes_outside_split")

    def _cases(field: str) -> list[Any]:
        relative = _required_string(raw.get(f"{field}_path"), f"{field}_path")
        path = (root / relative).resolve()
        if not _within(root, path):
            raise EvaluationSuiteError("suite_cases_outside_suite_directory")
        expected = _required_string(raw.get(f"{field}_sha256"), f"{field}_sha256").lower()
        if _hash_file(path) != expected:
            raise EvaluationSuiteError(f"suite_{field}_hash_mismatch")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, list) or not value:
            raise EvaluationSuiteError(f"suite_{field}_missing")
        return value

    rag_cases = [
        _multi_document_case(
            case, split=split, document_ids=document_ids,
            document_requires={doc.document_id: doc.requires for doc in documents},
        )
        for case in _cases("rag_cases")
        if isinstance(case, dict) and case.get("split") == split
    ]
    if not rag_cases:
        raise EvaluationSuiteError("suite_rag_cases_missing")
    agent_cases = [_validate_case(case, kind="agent") for case in _cases("agent_cases")]
    ids = [case["case_id"] for case in [*rag_cases, *agent_cases]]
    if len(ids) != len(set(ids)):
        raise EvaluationSuiteError("suite_case_id_not_unique")
    business_date = _optional_date(raw.get("business_date"), "business_date")
    allowlist = (raw.get("knowledge_base") or {}).get("redaction_allowlist") or None
    if allowlist is not None and not isinstance(allowlist, dict):
        raise EvaluationSuiteError("suite_redaction_allowlist_invalid")
    # Same algorithm as the resume dataset: id TAB sha256 LF, sorted by id.
    corpus_sha256 = hashlib.sha256(
        "".join(f"{doc.document_id}\t{doc.sha256}\n" for doc in sorted(
            documents, key=lambda item: item.document_id
        )).encode("utf-8")
    ).hexdigest()
    split_suite_name = f"{suite_name}-{split}"
    dataset_hash = sha256(
        {
            "suite": split_suite_name,
            "version": version,
            "corpus_sha256": corpus_sha256,
            "documents": [
                {key: value for key, value in vars(doc).items() if key != "path"}
                for doc in sorted(documents, key=lambda item: item.document_id)
            ],
            "business_date": business_date,
            "redaction_allowlist": allowlist,
            "rag_cases": rag_cases,
            "agent_cases": agent_cases,
        }
    )
    return EvaluationSuite(
        path=manifest_path,
        suite_name=split_suite_name,
        version=version,
        corpus_path=root,
        corpus_sha256=corpus_sha256,
        rag_cases=rag_cases,
        agent_cases=agent_cases,
        dataset_hash=dataset_hash,
        split=split,
        documents=tuple(documents),
        business_date=business_date,
        redaction_allowlist=allowlist,
    )


def load_evaluation_suite(path: str | Path, *, split: str | None = None) -> EvaluationSuite:
    manifest_path = Path(path).resolve()
    if manifest_path.is_dir():
        manifest_path = manifest_path / "manifest.json"
    raw = _load_json(manifest_path)
    if raw.get("layout") == MULTI_DOCUMENT_LAYOUT:
        return _load_multi_document(manifest_path, raw, split)
    if split is not None:
        raise EvaluationSuiteError("suite_split_not_supported")
    suite_name = _required_string(raw.get("suite"), "suite")
    version = _required_string(raw.get("version"), "version")
    corpus = raw.get("corpus")
    if not isinstance(corpus, dict):
        raise EvaluationSuiteError("suite_corpus_missing")
    relative_corpus = _required_string(corpus.get("path"), "corpus_path")
    corpus_path = (manifest_path.parent / relative_corpus).resolve()
    if not _within(manifest_path.parent, corpus_path):
        raise EvaluationSuiteError("suite_corpus_outside_suite_directory")
    expected_corpus_hash = _required_string(corpus.get("sha256"), "corpus_sha256").lower()
    try:
        actual_corpus_hash = hashlib.sha256(corpus_path.read_bytes()).hexdigest()
    except OSError as exc:
        raise EvaluationSuiteError("suite_corpus_unreadable") from exc
    if actual_corpus_hash != expected_corpus_hash:
        raise EvaluationSuiteError("suite_corpus_hash_mismatch")

    raw_rag_cases = raw.get("rag_cases")
    raw_agent_cases = raw.get("agent_cases")
    if not isinstance(raw_rag_cases, list) or not raw_rag_cases:
        raise EvaluationSuiteError("suite_rag_cases_missing")
    if not isinstance(raw_agent_cases, list) or not raw_agent_cases:
        raise EvaluationSuiteError("suite_agent_cases_missing")
    rag_cases = [_validate_case(case, kind="rag") for case in raw_rag_cases]
    agent_cases = [_validate_case(case, kind="agent") for case in raw_agent_cases]
    ids = [case["case_id"] for case in [*rag_cases, *agent_cases]]
    if len(ids) != len(set(ids)):
        raise EvaluationSuiteError("suite_case_id_not_unique")

    # This is the protected, portable dataset identity. It deliberately omits
    # generated chunk UUIDs and the local path where the corpus happened to be
    # checked out.
    dataset_hash = sha256(
        {
            "suite": suite_name,
            "version": version,
            "corpus_sha256": actual_corpus_hash,
            "rag_cases": rag_cases,
            "agent_cases": agent_cases,
        }
    )
    return EvaluationSuite(
        path=manifest_path,
        suite_name=suite_name,
        version=version,
        corpus_path=corpus_path,
        corpus_sha256=actual_corpus_hash,
        rag_cases=rag_cases,
        agent_cases=agent_cases,
        dataset_hash=dataset_hash,
    )
