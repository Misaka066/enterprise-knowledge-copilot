"""Read backup and restore-drill freshness markers without exposing their contents."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings
from app.observability.metrics import (
    set_backup_last_success,
    set_recovery_duration,
    set_restore_drill_last_success,
)


def _marker_timestamp(path: Path) -> float:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        value = str(payload.get("completed_at") or "")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return 0.0
        return max(0.0, parsed.astimezone(timezone.utc).timestamp())
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return 0.0


def _marker_duration(path: Path) -> float:
    """Read an optional duration emitted by backup/restore tooling.

    Older markers only contain ``completed_at`` and intentionally map to zero;
    this keeps metric refresh backwards-compatible until the next drill writes
    a duration.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        duration = payload.get("duration_seconds")
        if duration is not None:
            return max(0.0, float(duration))
        started = datetime.fromisoformat(str(payload.get("started_at")).replace("Z", "+00:00"))
        completed = datetime.fromisoformat(str(payload.get("completed_at")).replace("Z", "+00:00"))
        if started.tzinfo is None or completed.tzinfo is None:
            return 0.0
        return max(0.0, (completed - started).total_seconds())
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return 0.0


def refresh_operational_freshness(upload_dir: str | Path | None = None) -> dict[str, float]:
    directory = Path(upload_dir or settings.upload_dir) / ".operations"
    backup = _marker_timestamp(directory / "backup-success.json")
    restore = _marker_timestamp(directory / "restore-drill-success.json")
    restore_duration = _marker_duration(directory / "restore-drill-success.json")
    set_backup_last_success(backup)
    set_restore_drill_last_success(restore)
    set_recovery_duration(restore_duration, operation="restore_drill")
    return {
        "backup": backup,
        "restore_drill": restore,
        "restore_drill_duration": restore_duration,
    }
