"""Promote a reviewed candidate baseline to the protected baseline.

Separate from the generating run on purpose: the evaluation command may only
write an unapproved candidate, and only this command — given an explicit owner
decision that names the exact candidate hash and source run — may write
``approved: true``. It performs no provider calls and no database access.

Example:
    python -m scripts.promote_eval_baseline \
        --suite evals/real_provider_it_ops_v1.json \
        --candidate evals/baselines/real_provider_it_ops_v1.candidate.json \
        --decision docs/evidence/baseline-review-decision.json \
        --baseline evals/baselines/real_provider_it_ops_v1.json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.evaluation.baseline import (
    BaselineValidationError,
    build_promoted_payload,
    load_candidate_file,
    validate_baseline_payload,
)
from app.evaluation.suite import load_evaluation_suite


def _load_decision(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BaselineValidationError("baseline_promotion_decision_unreadable") from exc
    if not isinstance(payload, dict):
        raise BaselineValidationError("baseline_promotion_decision_invalid")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="promote a reviewed candidate baseline")
    parser.add_argument("--suite", required=True)
    parser.add_argument(
        "--split",
        choices=("dev", "holdout"),
        help="split of a multi-document suite; the split is part of the dataset identity",
    )
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--decision", required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate the candidate and decision without writing the baseline",
    )
    args = parser.parse_args()

    suite = load_evaluation_suite(args.suite, split=args.split)
    baseline_path = Path(args.baseline)
    try:
        candidate = load_candidate_file(
            Path(args.candidate),
            suite_name=suite.suite_name,
            dataset_version=suite.version,
            dataset_hash=suite.dataset_hash,
        )
        decision = _load_decision(Path(args.decision))
        promoted = build_promoted_payload(
            candidate,
            decision=decision,
            promoted_at=datetime.now(timezone.utc).isoformat(),
        )
        # 提升结果必须自身满足受保护 baseline 的全部校验，否则不落盘。
        validate_baseline_payload(
            promoted,
            suite_name=suite.suite_name,
            dataset_version=suite.version,
            dataset_hash=suite.dataset_hash,
        )
    except BaselineValidationError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.dry_run:
        print(
            json.dumps(
                {
                    "status": "validated",
                    "candidate_hash": promoted["source_candidate_hash"],
                    "source_run_id": promoted["source_run_id"],
                    "written": False,
                },
                ensure_ascii=False,
            )
        )
        return 0

    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_path.write_text(
        json.dumps(promoted, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "status": "promoted",
                "baseline": str(baseline_path),
                "candidate_hash": promoted["source_candidate_hash"],
                "source_run_id": promoted["source_run_id"],
                "reviewer": promoted["review"]["reviewer"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
