"""Standard-library validator for it_ops_multiformat_v1.

No network, no application imports, no writes. From the repository root:

    python3 backend/evals/it_ops_multiformat_v1/validate.py [--json]

Checks file hashes, split isolation, case structure, category counts and that
every positive anchor is a verbatim substring of its document's canonical
text (``source_text/``). Lines marked ``[图片]`` or ``[隐藏表]`` only exist as
pixels or in a hidden sheet: only cases that ``require`` vision may anchor
there. Whether the application's parsers actually extract each anchor is
checked separately by ``backend/tests/test_multiformat_suite.py``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import unicodedata
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CATEGORIES = {
    "exact_term_numeric", "contact_network", "docx_steps_screenshot", "pdf_table_columns",
    "long_document", "version_distractor", "multi_part", "unanswerable",
}
MARKERS = ("[图片] ", "[隐藏表] ")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _norm(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def validate_dataset(root: Path = ROOT) -> dict:
    root = Path(root).resolve()
    errors: list[str] = []
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    documents = {doc["document_id"]: doc for doc in manifest["documents"]}
    if len(documents) != len(manifest["documents"]):
        errors.append("duplicate document_id")
    visible: dict[str, str] = {}
    everything: dict[str, str] = {}
    for document_id, doc in documents.items():
        for key, sha_key in (("path", "sha256"), ("source_text_path", "source_text_sha256")):
            path = root / doc[key]
            if not path.is_file():
                errors.append(f"{document_id}: missing {doc[key]}")
            elif _sha(path) != doc[sha_key]:
                errors.append(f"{document_id}: {sha_key} mismatch")
        text_path = root / doc["source_text_path"]
        text = text_path.read_text(encoding="utf-8") if text_path.is_file() else ""
        lines = text.splitlines()
        everything[document_id] = _norm("\n".join(line.split("] ", 1)[-1] for line in lines))
        visible[document_id] = _norm("\n".join(line for line in lines if not line.startswith(MARKERS)))
        supersedes = (doc.get("applicability") or {}).get("supersedes")
        if supersedes and documents.get(supersedes, {}).get("split") != doc["split"]:
            errors.append(f"{document_id}: supersedes a document outside its split")

    for field in ("rag_cases", "agent_cases"):
        path = root / manifest[f"{field}_path"]
        if _sha(path) != manifest[f"{field}_sha256"]:
            errors.append(f"{field}: sha256 mismatch")
    cases = json.loads((root / manifest["rag_cases_path"]).read_text(encoding="utf-8"))
    ids = [case["case_id"] for case in cases]
    if len(ids) != len(set(ids)):
        errors.append("duplicate case_id")
    questions = [case["question"] for case in cases]
    if len(questions) != len(set(questions)):
        errors.append("duplicate question")
    for case in cases:
        case_id = case["case_id"]
        if case["category"] not in CATEGORIES:
            errors.append(f"{case_id}: unknown category")
        refusal = case["expected_outcome"] == "refusal"
        if refusal != (case["category"] == "unanswerable"):
            errors.append(f"{case_id}: refusal outcome and category disagree")
        if refusal and case["evidence_anchors"]:
            errors.append(f"{case_id}: refusal with positive evidence")
        if not refusal and not case["evidence_anchors"]:
            errors.append(f"{case_id}: answer without evidence")
        rules = case.get("scoring_rubric") or {}
        if set(rules) != {"required", "optional", "forbidden"} or not rules["required"]:
            errors.append(f"{case_id}: scoring rubric needs required, optional and forbidden points")
        elif any(not isinstance(point, str) or not point.strip() for points in rules.values() for point in points):
            errors.append(f"{case_id}: empty scoring point")
        for document_id in case["source_document_ids"]:
            if documents.get(document_id, {}).get("split") != case["split"]:
                errors.append(f"{case_id}: source {document_id} outside split")
        vision = "vision" in (case.get("requires") or [])
        for anchor in case["evidence_anchors"]:
            needs = documents.get(anchor["document_id"], {}).get("requires") or []
            if needs and not set(needs) <= set(case.get("requires") or []):
                errors.append(f"{case_id}: anchored in {anchor['document_id']}, which requires {needs}")
        for anchor in case["evidence_anchors"]:
            document_id = anchor["document_id"]
            if documents.get(document_id, {}).get("split") != case["split"]:
                errors.append(f"{case_id}: anchor document outside split")
                continue
            haystack = everything if vision else visible
            if _norm(anchor["quote"]) not in haystack[document_id]:
                errors.append(f"{case_id}: anchor not in {document_id}: {anchor['quote'][:40]}")
    counts = {
        "documents": len(documents),
        "documents_by_split": dict(Counter(doc["split"] for doc in documents.values())),
        "documents_by_format": dict(Counter(doc["format"] for doc in documents.values())),
        "rag_cases": len(cases),
        "rag_by_split": dict(Counter(case["split"] for case in cases)),
        "rag_by_split_category": {
            split: dict(Counter(case["category"] for case in cases if case["split"] == split))
            for split in ("dev", "holdout")
        },
        "requires_vision": sum(1 for case in cases if "vision" in (case.get("requires") or [])),
    }
    return {"ok": not errors, "errors": errors, "counts": counts}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args()
    report = validate_dataset(Path(args.root))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("ok" if report["ok"] else "FAILED")
        for error in report["errors"]:
            print(" -", error)
        print(json.dumps(report["counts"], ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
