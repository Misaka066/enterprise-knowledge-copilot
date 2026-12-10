"""Which failed provider calls may be settled without a charge.

The ledger stays fail-closed: a failure is charged the full reservation unless
every attempt behind it provably did no billable work. Proof means an internal
block before dispatch (budget, sticky guard, open circuit), an outright
refusal from the provider (a 4xx that rejects the request before any model
work: bad request, auth, not found, too large, unprocessable, rate limited), or
a body that is a gateway's HTML page instead of a model response. Transport
errors (including connection failures, which carry no proof of non-dispatch),
5xx, timeouts, broken or cancelled streams and malformed model bodies stay
charged: a relay may already have paid upstream.

A gateway page is the one judgement call: the relay answered with its own HTML
(maintenance, login wall) instead of forwarding a model response, so no model
output exists to bill. If a relay ever bills upstream behind such a page, the
provider invoice, not this internal budget ledger, is the source of truth.
"""

from __future__ import annotations

import httpx

from app.providers.base import ProviderInvalidResponseError, ProviderRequestNotSentError

# Failures of earlier retry attempts ride on the exception that is finally
# raised, so the settlement judges the whole logical call, not its last try.
ATTEMPT_FAILURES_ATTR = "provider_attempt_failures"

# 4xx statuses that refuse the request up front. Anything else in 4xx (408,
# 409, 499, vendor-specific codes) may follow partial upstream work.
_REFUSAL_STATUSES = frozenset({400, 401, 403, 404, 413, 422, 429})


def _attempt_unbilled(exc: BaseException) -> str | None:
    from app.observability.budget import ModelBudgetExceededError

    if isinstance(exc, (ProviderRequestNotSentError, ModelBudgetExceededError)):
        return "not_sent"
    if getattr(exc, "code", None) == "provider_circuit_open":
        return "circuit_open"
    if isinstance(exc, httpx.HTTPStatusError):
        status = int(exc.response.status_code)
        if status in _REFUSAL_STATUSES:
            return f"http_{status}"
        return None
    if isinstance(exc, ProviderInvalidResponseError) and exc.gateway_page:
        return "gateway_page"
    return None


def unbilled_failure_reason(exc: BaseException) -> str | None:
    """The reason a failed call cost nothing, or ``None`` when it must be
    charged conservatively."""

    attempts = [*getattr(exc, ATTEMPT_FAILURES_ATTR, ()), exc]
    reasons = [_attempt_unbilled(attempt) for attempt in attempts]
    if any(reason is None for reason in reasons):
        return None
    return reasons[-1]


def carry_attempt_failures(exc: BaseException, earlier: list[BaseException]) -> None:
    if not earlier:
        return
    try:
        setattr(
            exc,
            ATTEMPT_FAILURES_ATTR,
            [*earlier, *getattr(exc, ATTEMPT_FAILURES_ATTR, ())],
        )
    except (AttributeError, TypeError):  # pragma: no cover - exotic exception types
        pass
