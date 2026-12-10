"""Protected real-provider evaluation baseline validation."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from app.evaluation.provenance import QUALITY_METRICS, sha256


BASELINE_METRICS = (*QUALITY_METRICS, "total_cost", "p95_latency_ms")
CANDIDATE_KIND = "candidate"
PROTECTED_KIND = "protected"
# 审批信封与提升记账不进入内容哈希：提升只翻转信封，
# 因此 protected baseline 可以随时重算并与 source_candidate_hash 比对。
_HASH_EXCLUDED_KEYS = frozenset(
    {
        "candidate_hash",
        "approved",
        "kind",
        "source_candidate_hash",
        "promoted_at",
        "review",
    }
)
_FORBIDDEN_KEY_PARTS = (
    "api_key",
    "authorization",
    "cookie",
    "credential",
    "password",
    "prompt_content",
    "raw_response",
    "secret",
    "token",
)
_FORBIDDEN_KEY_NAMES = frozenset(
    {
        "prompt",
        "prompt_text",
        "prompt_body",
        "messages",
        "raw",
        "provider_response",
        "raw_provider_response",
    }
)
_SAFE_TOKEN_METRIC_NAMES = frozenset(
    {
        "token_in",
        "token_out",
        "p50_first_token_latency_ms",
        "p95_first_token_latency_ms",
    }
)


class BaselineValidationError(ValueError):
    """Raised when a protected baseline cannot be used for a gate."""


def _walk_keys(value: Any) -> list[str]:
    keys: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            keys.append(str(key))
            keys.extend(_walk_keys(child))
    elif isinstance(value, list):
        for child in value:
            keys.extend(_walk_keys(child))
    return keys


def validate_baseline_payload(
    payload: Any,
    *,
    suite_name: str,
    dataset_version: str,
    dataset_hash: str,
    require_approved: bool = True,
    require_metrics: bool = True,
) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        raise BaselineValidationError("protected_baseline_invalid")
    if payload.get("suite") != suite_name or payload.get("version") != dataset_version:
        raise BaselineValidationError("protected_baseline_identity_mismatch")
    if payload.get("dataset_hash") != dataset_hash:
        raise BaselineValidationError("protected_baseline_identity_mismatch")
    if require_approved and payload.get("approved") is not True:
        raise BaselineValidationError("protected_baseline_not_approved")

    forbidden = [
        key
        for key in _walk_keys(payload)
        if key.casefold() not in _SAFE_TOKEN_METRIC_NAMES
        and (
            key.casefold() in _FORBIDDEN_KEY_NAMES
            or any(part in key.casefold() for part in _FORBIDDEN_KEY_PARTS)
        )
    ]
    if forbidden:
        raise BaselineValidationError("protected_baseline_contains_secret_field")

    for field in ("source_run_id", "generated_at"):
        if require_approved and (
            not isinstance(payload.get(field), str)
            or not str(payload.get(field) or "").strip()
        ):
            raise BaselineValidationError(f"protected_baseline_missing_{field}")

    metrics = payload.get("metrics")
    if metrics is None and not require_metrics:
        return None
    if not isinstance(metrics, dict):
        raise BaselineValidationError("protected_baseline_metrics_invalid")
    if require_metrics:
        missing = [name for name in BASELINE_METRICS if name not in metrics]
        if missing:
            raise BaselineValidationError("protected_baseline_metrics_missing:" + ",".join(missing))
    for name, value in metrics.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)):
            raise BaselineValidationError(f"protected_baseline_metric_invalid:{name}")
    return metrics


def load_baseline_file(
    path: Path,
    *,
    suite_name: str,
    dataset_version: str,
    dataset_hash: str,
    require_approved: bool = True,
    require_metrics: bool = True,
) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BaselineValidationError("protected_baseline_unreadable") from exc
    return validate_baseline_payload(
        payload,
        suite_name=suite_name,
        dataset_version=dataset_version,
        dataset_hash=dataset_hash,
        require_approved=require_approved,
        require_metrics=require_metrics,
    )


def validate_scoring_contract(
    payload: dict[str, Any], *, scoring_contract: dict[str, Any], rebaseline: bool = False,
) -> None:
    """A candidate export never opts out of the protected scoring contract."""
    if payload.get("scoring_contract") != scoring_contract and not rebaseline:
        raise BaselineValidationError("protected_baseline_scoring_contract_mismatch:use_rebaseline")


def baseline_provenance(payload: dict[str, Any]) -> dict[str, Any]:
    """External identity; source_run_id need not exist in the local database."""
    return {
        "source": "protected_file",
        "suite": payload["suite"],
        "version": payload["version"],
        "dataset_hash": payload["dataset_hash"],
        "source_run_id": payload["source_run_id"],
        "content_hash": candidate_content_hash(payload),
        "source_candidate_hash": payload.get("source_candidate_hash"),
    }


def candidate_content_hash(payload: dict[str, Any]) -> str:
    """Hash a candidate's reviewable content, excluding its approval envelope.

    ``approved``/``kind``/``review``/``promoted_at``/``source_candidate_hash``
    are approval bookkeeping and ``candidate_hash`` is the hash itself, so a
    promotion that only flips the envelope keeps the same content hash. Any
    change to metrics, identity or provenance changes it, which is what makes
    review-then-promote detect drift.
    """
    return sha256(
        {key: value for key, value in payload.items() if key not in _HASH_EXCLUDED_KEYS}
    )


def validate_candidate_payload(
    payload: Any,
    *,
    suite_name: str,
    dataset_version: str,
    dataset_hash: str,
) -> dict[str, Any]:
    """Validate an unapproved candidate baseline and its self-declared hash."""
    if not isinstance(payload, dict):
        raise BaselineValidationError("candidate_baseline_invalid")
    if payload.get("kind") != CANDIDATE_KIND:
        raise BaselineValidationError("candidate_baseline_kind_invalid")
    if payload.get("approved") is not False:
        raise BaselineValidationError("candidate_baseline_must_not_be_approved")
    validate_baseline_payload(
        payload,
        suite_name=suite_name,
        dataset_version=dataset_version,
        dataset_hash=dataset_hash,
        require_approved=False,
        require_metrics=True,
    )
    for field in ("source_run_id", "generated_at"):
        if not str(payload.get(field) or "").strip():
            raise BaselineValidationError(f"candidate_baseline_missing_{field}")
    declared = str(payload.get("candidate_hash") or "")
    if not declared:
        raise BaselineValidationError("candidate_baseline_missing_candidate_hash")
    if declared != candidate_content_hash(payload):
        raise BaselineValidationError("candidate_baseline_content_drift")
    return payload


def load_candidate_file(
    path: Path,
    *,
    suite_name: str,
    dataset_version: str,
    dataset_hash: str,
) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BaselineValidationError("candidate_baseline_unreadable") from exc
    return validate_candidate_payload(
        payload,
        suite_name=suite_name,
        dataset_version=dataset_version,
        dataset_hash=dataset_hash,
    )


def build_promoted_payload(
    candidate: dict[str, Any],
    *,
    decision: dict[str, Any],
    promoted_at: str,
) -> dict[str, Any]:
    """Turn a reviewed candidate into a protected baseline.

    The promotion refuses anything but an explicit ``approved`` decision that
    names the exact candidate hash and source run it reviewed, so a generating
    run can never mark its own output approved and a stale decision cannot be
    replayed onto a newer candidate.
    """
    if str(decision.get("decision") or "").strip().casefold() != "approved":
        raise BaselineValidationError("baseline_promotion_decision_not_approved")
    for field in ("reviewer", "decided_at", "candidate_hash", "source_run_id"):
        if not str(decision.get(field) or "").strip():
            raise BaselineValidationError(f"baseline_promotion_missing_{field}")
    if str(decision["candidate_hash"]).strip() != str(candidate.get("candidate_hash")):
        raise BaselineValidationError("baseline_promotion_candidate_hash_mismatch")
    if str(decision["source_run_id"]).strip() != str(candidate.get("source_run_id")):
        raise BaselineValidationError("baseline_promotion_source_run_mismatch")
    promoted = {
        **{key: value for key, value in candidate.items() if key != "candidate_hash"},
        "approved": True,
        "kind": PROTECTED_KIND,
        "source_candidate_hash": str(candidate["candidate_hash"]),
        "promoted_at": promoted_at,
        "review": {
            "decision": "approved",
            "reviewer": str(decision["reviewer"]).strip(),
            "decided_at": str(decision["decided_at"]).strip(),
            "notes": str(decision.get("notes") or "").strip(),
        },
    }
    return promoted
