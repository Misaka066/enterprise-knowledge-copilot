"""模型调用的请求归因上下文；Provider 只读取此小接口。"""
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass


@dataclass(frozen=True)
class CostAttribution:
    workspace_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    conversation_id: uuid.UUID | None = None
    agent_run_id: uuid.UUID | None = None
    request_id: str | None = None
    # Stable client/turn identity used to derive provider ledger keys so a
    # retried logical call reuses the same reservation instead of double-billing.
    logical_request_key: str | None = None
    # Worker retries re-enter with a fresh execution context, so the in-process
    # call counter restarts at 1 and would re-derive attempt 1's ledger identity.
    # Callers whose logical key survives across retries (ingest jobs) pass the
    # persisted attempt so each attempt gets its own provider call identity while
    # staying replayable within one attempt. None keeps the single-attempt shape.
    logical_request_attempt: int | None = None
    idempotency_key: str | None = None
    # Background work started before a user reaches 100% may use the bounded
    # overdraft path. Interactive turns always leave this false.
    allow_user_budget_overdraft: bool = False


_current: ContextVar[CostAttribution] = ContextVar(
    "cost_attribution", default=CostAttribution()
)
# Per-attribution counters so the same purpose can be invoked more than once
# inside a turn (e.g. regenerate loops) without colliding ledger identities.
_call_counts: ContextVar[dict[str, int] | None] = ContextVar(
    "provider_call_counts", default=None
)


def current_cost_attribution() -> CostAttribution:
    return _current.get()


def set_cost_attribution(attribution: CostAttribution) -> Token:
    _call_counts.set({})
    return _current.set(attribution)


def reset_cost_attribution(token: Token) -> None:
    _current.reset(token)
    _call_counts.set(None)


def next_provider_call_sequence(*, logical_request_key: str, purpose: str) -> int:
    """Return a 1-based sequence for one purpose under the active logical request."""

    counts = _call_counts.get()
    if counts is None:
        counts = {}
        _call_counts.set(counts)
    key = f"{logical_request_key}\x1f{purpose}"
    counts[key] = counts.get(key, 0) + 1
    return counts[key]
