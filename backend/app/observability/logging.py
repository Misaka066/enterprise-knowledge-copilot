"""Structured logging with strict field and value redaction."""

from __future__ import annotations

import json
import hashlib
import logging
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any

from app.observability.context import current_context
from app.observability.cost_context import current_cost_attribution


_SENSITIVE_KEY_PARTS = frozenset(
    {
        "authorization",
        "cookie",
        "credential",
        "password",
        "secret",
        "token",
        "api_key",
        "apikey",
    }
)
_SENSITIVE_KEYS = frozenset(
    {
        "arguments",
        "content",
        "document_content",
        "messages",
        "prompt",
        "prompt_body",
        "prompt_text",
        "provider_response",
        "raw_document",
        "raw_response",
    }
)
_BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/-]+")
_ASSIGNMENT_RE = re.compile(
    r"(?i)(api[_ -]?key|token|secret|password|cookie)\s*[:=]\s*[^\s,;]+"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_PROVIDER_KEY_RE = re.compile(r"\b(?:sk|rk|pk)-[A-Za-z0-9_-]{12,}\b", re.IGNORECASE)
_MAX_MESSAGE_LENGTH = 1024
_defaults: dict[str, str] = {
    "service": "backend",
    "environment": "unknown",
    "release": "unknown",
}


def _is_sensitive_key(key: object) -> bool:
    normalized = str(key).casefold().replace("-", "_").replace(" ", "_")
    return normalized in _SENSITIVE_KEYS or any(
        part in normalized for part in _SENSITIVE_KEY_PARTS
    )


def _redact_text(value: str) -> str:
    cleaned = _BEARER_RE.sub("Bearer [redacted]", value)
    cleaned = _ASSIGNMENT_RE.sub(r"\1=[redacted]", cleaned)
    cleaned = _JWT_RE.sub("[redacted-jwt]", cleaned)
    cleaned = _PROVIDER_KEY_RE.sub("[redacted-key]", cleaned)
    if len(cleaned) > _MAX_MESSAGE_LENGTH:
        return cleaned[:_MAX_MESSAGE_LENGTH] + "...[truncated]"
    return cleaned


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): "[redacted]" if _is_sensitive_key(key) else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _identifier_ref(value: object, *, namespace: str, prefix: str) -> str:
    """Return a stable, non-reversible reference for UUID-scoped identities."""

    try:
        normalized = str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return f"{prefix}_redacted"
    digest = hashlib.sha256(f"ekc-log-{namespace}-v1:{normalized}".encode()).hexdigest()
    return f"{prefix}_{digest[:16]}"


_LOG_FIELDS = (
    "event",
    "service",
    "environment",
    "release",
    "route",
    "method",
    "status",
    "outcome",
    "latency_ms",
    "duration_ms",
    "request_id",
    "trace_id",
    "task_id",
    "model_call_id",
    "knowledge_base_id",
    "conversation_id",
    "agent_run_id",
    "job_id",
    "provider",
    "model",
    "capability",
    "purpose",
    "tool",
    "job_type",
    "error_code",
    "attempt",
    "retry_count",
    "cost_usd",
    "currency",
)


def _apply_safe_fields(payload: dict[str, Any], values: dict[str, Any]) -> None:
    for key in _LOG_FIELDS:
        value = values.get(key)
        if value is not None:
            payload[key] = redact(value)

    workspace_id = values.get("workspace_id")
    if workspace_id is not None:
        payload["workspace_ref"] = _identifier_ref(
            workspace_id, namespace="workspace", prefix="ws"
        )
    user_id = values.get("user_id")
    if user_id is not None:
        payload["user_ref"] = _identifier_ref(user_id, namespace="user", prefix="usr")


class JsonFormatter(logging.Formatter):
    """Emit one JSON object per line without serializing request payloads."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "service": _defaults["service"],
            "environment": _defaults["environment"],
            "release": _defaults["release"],
            "event": getattr(record, "event", "log"),
            "message": _redact_text(record.getMessage()),
            "request_id": None,
            "trace_id": None,
            "task_id": None,
            "model_call_id": None,
            "workspace_ref": None,
            "user_ref": None,
            "route": None,
            "status": None,
            "duration_ms": None,
        }
        context = current_context()
        _apply_safe_fields(payload, context)
        _apply_safe_fields(
            payload,
            {key: getattr(record, key, None) for key in (*_LOG_FIELDS, "workspace_id", "user_id")},
        )
        attribution = current_cost_attribution()
        if payload["workspace_ref"] is None and attribution.workspace_id is not None:
            payload["workspace_ref"] = _identifier_ref(
                attribution.workspace_id, namespace="workspace", prefix="ws"
            )
        if payload["user_ref"] is None and attribution.user_id is not None:
            payload["user_ref"] = _identifier_ref(
                attribution.user_id, namespace="user", prefix="usr"
            )
        if payload["task_id"] is None:
            payload["task_id"] = payload.get("job_id") or payload.get("agent_run_id")
        if payload["duration_ms"] is None and payload.get("latency_ms") is not None:
            payload["duration_ms"] = payload["latency_ms"]
        if record.exc_info:
            exc_type = record.exc_info[0]
            payload["exception_type"] = exc_type.__name__ if exc_type else "Exception"
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def configure_logging(*, debug: bool, service: str, environment: str, release: str) -> None:
    """Install one stdout handler. Repeated startup hooks remain idempotent."""
    _defaults.update(
        {
            "service": service or "backend",
            "environment": environment or "unknown",
            "release": release or "unknown",
        }
    )
    root = logging.getLogger()
    for handler in root.handlers:
        if getattr(handler, "_ekc_structured", False):
            return
    handler = logging.StreamHandler(sys.stdout)
    handler._ekc_structured = True  # type: ignore[attr-defined]
    handler.setFormatter(JsonFormatter())
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    logging.getLogger("uvicorn.access").handlers.clear()
    logging.getLogger("uvicorn.access").propagate = True
    logging.getLogger(__name__).info(
        "logging configured",
        extra={
            "event": "logging.configured",
            "service": service,
            "environment": environment,
            "release": release,
        },
    )


def log_event(logger: logging.Logger, event: str, *, level: int = logging.INFO, **fields: Any) -> None:
    """Emit a structured event with a bounded, allow-listed call-site surface."""
    logger.log(level, event, extra={"event": event, **redact(fields)})
