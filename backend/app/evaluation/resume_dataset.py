"""Standard-library adapter for the synthetic resume evaluation dataset.

Importing this module never imports app.config, a database driver or a provider.
The maintained dataset validator is trusted repository code; a supplied dataset
directory is treated only as data, never as an executable validator location.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import runpy
import unicodedata
from typing import Any


BACKEND = Path(__file__).resolve().parents[2]
DEFAULT_DATASET = BACKEND / "evals/resume_it_ops_v1"


class ResumeDatasetError(ValueError):
    pass


@dataclass(frozen=True)
class ResumeDataset:
    root: Path
    manifest: dict[str, Any]
    documents: list[dict[str, Any]]
    rag_cases: list[dict[str, Any]]
    contract_cases: list[dict[str, Any]]
    validation: dict[str, Any]

    def select(self, split: str, max_cases: int | None = None) -> list[dict[str, Any]]:
        if split not in {"dev", "holdout"}:
            raise ResumeDatasetError("split_must_be_dev_or_holdout")
        if max_cases is not None and max_cases < 1:
            raise ResumeDatasetError("max_cases_must_be_positive")
        rows = [case for case in self.rag_cases if case["split"] == split]
        return rows[:max_cases] if max_cases is not None else rows

    def inspect(self) -> dict[str, Any]:
        return {
            "dataset_id": self.manifest["dataset_id"],
            "dataset_version": self.manifest["dataset_version"],
            "hashes": self.validation["hashes"],
            "counts": self.validation["counts"],
            "splits": {
                split: {
                    "documents": [doc["document_id"] for doc in self.documents if doc["split"] == split],
                    "categories": dict(Counter(case["category"] for case in self.select(split))),
                    "case_ids": [case["case_id"] for case in self.select(split)],
                } for split in ("dev", "holdout")
            },
            "contracts": {"total": len(self.contract_cases), "executed": 0,
                          "status": "pending_behavior_execution"},
            "limitations": self.validation["limits"],
        }


def load_resume_dataset(root: str | Path = DEFAULT_DATASET) -> ResumeDataset:
    root = Path(root).resolve()
    # Reuse the corpus owner's exact checks, including hashes, split isolation,
    # duplicate questions and positive versus boundary evidence semantics.
    validate = runpy.run_path(str(DEFAULT_DATASET / "validate.py"))["validate_dataset"]
    validation = validate(root)
    if not validation["ok"]:
        raise ResumeDatasetError("dataset_invalid: " + "; ".join(validation["errors"][:8]))
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    return ResumeDataset(
        root=root, manifest=manifest, documents=manifest["documents"],
        rag_cases=json.loads((root / "rag_cases.json").read_text(encoding="utf-8")),
        contract_cases=json.loads((root / "contract_cases.json").read_text(encoding="utf-8")),
        validation=validation,
    )


def normalized_quote(value: str) -> str:
    # Markdown parsing can change table spacing and Unicode width. Do not strip
    # words, numbers or punctuation: that could turn an incorrect quote into gold.
    return "".join(unicodedata.normalize("NFKC", value).split())


def resolve_case_anchors(case: dict, chunks: list[dict]) -> tuple[list[str], list[dict]]:
    """Bind positive (document_id, quote) anchors to this ingestion's chunks.

    Overlapping chunks can contain the same quote. Each anchor is one evidence
    group satisfied by any matching chunk. The returned flat union is useful
    for citation/precision checks, never a list of individually required golds.
    Boundary anchors for refusals are deliberately never passed to Recall.
    """
    if case["expected_outcome"] == "refusal":
        if case["evidence_anchors"]:
            raise ResumeDatasetError("refusal_has_positive_gold")
        return [], []
    ids, mapping = [], []
    for anchor in case["evidence_anchors"]:
        matches = sorted(
            (chunk for chunk in chunks if chunk["document_id"] == anchor["document_id"]
             and normalized_quote(anchor["quote"]) in normalized_quote(chunk["content"])),
            key=lambda chunk: (chunk["seq"], chunk["id"]),
        )
        if not matches:
            raise ResumeDatasetError(f"anchor_not_in_ingested_chunks:{case['case_id']}:{anchor['document_id']}")
        for match in matches:
            if match["id"] not in ids:
                ids.append(match["id"])
        mapping.append({
            "document_id": anchor["document_id"],
            "quote_sha256": hashlib.sha256(anchor["quote"].encode()).hexdigest(),
            "matching_chunk_ids": [row["id"] for row in matches],
            "match_semantics": "any_chunk_satisfies_this_anchor",
        })
    return ids, mapping
