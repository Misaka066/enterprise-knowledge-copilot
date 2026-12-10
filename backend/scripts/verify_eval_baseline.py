"""Validate a reviewed real-provider baseline without contacting providers."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.evaluation.baseline import (
    BaselineValidationError,
    load_baseline_file,
    load_candidate_file,
)
from app.evaluation.suite import load_evaluation_suite


def main() -> int:
    parser = argparse.ArgumentParser(description="validate a protected evaluation baseline")
    parser.add_argument("--suite", required=True)
    parser.add_argument(
        "--split",
        choices=("dev", "holdout"),
        help="split of a multi-document suite; the split is part of the dataset identity",
    )
    parser.add_argument("--baseline", required=True)
    parser.add_argument(
        "--candidate",
        action="store_true",
        help="validate an unapproved candidate baseline (requires approved=false and a matching candidate_hash)",
    )
    args = parser.parse_args()
    suite = load_evaluation_suite(args.suite, split=args.split)
    try:
        if args.candidate:
            load_candidate_file(
                Path(args.baseline),
                suite_name=suite.suite_name,
                dataset_version=suite.version,
                dataset_hash=suite.dataset_hash,
            )
        else:
            load_baseline_file(
                Path(args.baseline),
                suite_name=suite.suite_name,
                dataset_version=suite.version,
                dataset_hash=suite.dataset_hash,
            )
    except BaselineValidationError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    kind = "candidate" if args.candidate else "baseline"
    print(f"{kind} valid: {Path(args.baseline)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
