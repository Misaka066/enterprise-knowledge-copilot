"""Request-scoped, safe observation context."""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any


_context: ContextVar[dict[str, str]] = ContextVar("observation_context", default={})


def current_context() -> dict[str, str]:
    """Return a copy so callers cannot mutate another task's context."""
    return dict(_context.get())


def bind_context(**values: Any) -> Token[dict[str, str]]:
    merged = current_context()
    for key, value in values.items():
        if value is not None:
            merged[str(key)] = str(value)
    return _context.set(merged)


def reset_context(token: Token[dict[str, str]]) -> None:
    _context.reset(token)


def request_id() -> str | None:
    return _context.get().get("request_id")


def trace_id() -> str | None:
    return _context.get().get("trace_id")
