"""Validate the native-contract mapping without loading application configuration."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "contract_cases.json"
ALLOWED = {"executable", "adapted", "not_applicable", "pending_verification"}


def validate_dataset(root: Path = ROOT) -> dict[str, object]:
    raw = (root / "contract_cases.json").read_bytes()
    data = json.loads(raw)
    cases = data.get("cases")
    if not isinstance(cases, list) or len(cases) != 20:
        raise ValueError("expected exactly 20 native cases")
    source_ids = [case.get("source_case_id") for case in cases]
    expected = [f"contract-{number:03d}" for number in range(1, 21)]
    if source_ids != expected:
        raise ValueError("source case mapping must cover contract-001 through contract-020 once in order")
    if any(case.get("disposition") not in ALLOWED or not case.get("reason") for case in cases):
        raise ValueError("each case requires an allowed disposition and a reason")
    return {
        "ok": True,
        "dataset_id": data["dataset_id"],
        "dataset_version": data["dataset_version"],
        "case_count": len(cases),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


if __name__ == "__main__":
    print(json.dumps(validate_dataset(), ensure_ascii=False, sort_keys=True))
