"""Opt-in synthetic-evaluation diagnostics, separate from public events/storage."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import re
from typing import Any

from app.observability.context import current_context


_records: ContextVar[list[dict] | None] = ContextVar("verifier_diagnostic_records", default=None)
_secrets: ContextVar[tuple[str, ...]] = ContextVar("verifier_diagnostic_secrets", default=())
_IDENTITIES = ("request_id", "trace_id", "turn_id", "run_id", "agent_run_id", "eval_run_id")


@contextmanager
def capture_verifier_diagnostics(
    records: list[dict], *, secrets: tuple[str, ...] = ()
) -> Iterator[None]:
    records_token = _records.set(records)
    secrets_token = _secrets.set(tuple(value for value in secrets if value))
    try:
        yield
    finally:
        _secrets.reset(secrets_token)
        _records.reset(records_token)


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        for secret in _secrets.get():
            value = value.replace(secret, "[REDACTED]")
        return re.sub(r"(?i)(?:sk-[\w-]+|bearer\s+[^\s,;]+)", "[REDACTED]", value)
    if isinstance(value, dict):
        return {str(key): _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    return value


def record_verifier_diagnostic(record: dict) -> None:
    records = _records.get()
    if records is None:
        return
    identities = {key: value for key, value in current_context().items() if key in _IDENTITIES}
    records.append(_clean({"verification_index": len(records) + 1, "identities": identities, **record}))
