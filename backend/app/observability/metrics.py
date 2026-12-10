"""Low-cardinality Prometheus metrics used by API, worker and provider code."""

from __future__ import annotations

import re
from typing import Any

try:  # Keep unit-only imports usable before dependency synchronization.
    from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest, start_http_server
except ImportError:  # pragma: no cover - exercised only in an incomplete local environment
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4"

    class _NoopMetric:
        def labels(self, *args: Any, **kwargs: Any):
            return self

        def inc(self, *args: Any, **kwargs: Any) -> None:
            return None

        def observe(self, *args: Any, **kwargs: Any) -> None:
            return None

        def set(self, *args: Any, **kwargs: Any) -> None:
            return None

    Counter = Gauge = Histogram = lambda *args, **kwargs: _NoopMetric()  # type: ignore[misc]

    def generate_latest() -> bytes:
        return b"# prometheus_client is not installed\n"

    def start_http_server(port: int, addr: str = "") -> None:
        return None


_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 45, 90)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)

HTTP_REQUESTS = Counter(
    "ekc_http_requests_total",
    "HTTP requests by route, method and status class.",
    ("route", "method", "status_class"),
)
HTTP_DURATION = Histogram(
    "ekc_http_request_duration_seconds",
    "End-to-end HTTP request duration.",
    ("route", "method", "outcome"),
    buckets=_LATENCY_BUCKETS,
)
RAG_REQUESTS = Counter("ekc_rag_requests_total", "RAG completions by outcome.", ("outcome",))
RAG_TTFT = Histogram(
    "ekc_rag_time_to_first_token_seconds", "RAG time to first token.", ("outcome",), buckets=_LATENCY_BUCKETS
)
RAG_DURATION = Histogram(
    "ekc_rag_completion_duration_seconds", "RAG completion duration.", ("outcome",), buckets=_LATENCY_BUCKETS
)
INGEST_QUALITY_RESULTS = Counter(
    "ekc_ingest_quality_results_total",
    "Document version quality outcomes.",
    ("outcome",),
)
INGEST_GOVERNANCE_RESULTS = Counter(
    "ekc_ingest_governance_results_total",
    "Document ingestion governance outcomes.",
    ("outcome",),
)
INGEST_PII_ENTITIES = Counter(
    "ekc_ingest_pii_entities_total",
    "PII entities handled locally by type and action.",
    ("entity_type", "action"),
)
INGEST_REVIEW_QUEUE = Gauge(
    "ekc_ingest_review_queue",
    "Document versions waiting for quality or redaction review.",
)
INGEST_REVIEW_OLDEST = Gauge(
    "ekc_ingest_review_oldest_seconds",
    "Age of the oldest document review candidate.",
)
INGEST_SCAN_PENDING = Gauge(
    "ekc_ingest_scan_pending",
    "Document versions waiting for antivirus scanning.",
)
INGEST_FAILED_INDEXED = Gauge(
    "ekc_ingest_failed_indexed",
    "Failed-quality document versions incorrectly marked indexed.",
)
SSE_INTERRUPTION = Counter(
    "ekc_sse_interruptions_total",
    "SSE streams interrupted or failed before a terminal event.",
    ("surface", "reason"),
)
PROVIDER_REQUESTS = Counter(
    "ekc_provider_requests_total",
    "Provider invocations by configured route and outcome.",
    ("provider", "model", "capability", "purpose", "outcome"),
)
PROVIDER_DURATION = Histogram(
    "ekc_provider_request_duration_seconds",
    "Provider invocation duration.",
    ("provider", "model", "capability", "purpose", "outcome"),
    buckets=_LATENCY_BUCKETS,
)
PROVIDER_ATTEMPTS = Counter(
    "ekc_provider_attempts_total",
    "Individual provider attempts, including retries and fallback attempts.",
    ("provider", "model", "capability", "purpose", "outcome"),
)
PROVIDER_RETRIES = Counter(
    "ekc_provider_retries_total",
    "Provider retries after the first attempt.",
    ("provider", "model", "capability", "purpose", "reason"),
)
TOOL_EXECUTIONS = Counter(
    "ekc_tool_executions_total", "Agent tool executions.", ("tool", "mode", "outcome")
)
TOOL_DURATION = Histogram(
    "ekc_tool_duration_seconds", "Agent tool execution duration.", ("tool", "mode", "outcome"), buckets=_LATENCY_BUCKETS
)
EXTERNAL_WRITE_INDETERMINATE = Counter(
    "ekc_external_write_indeterminate_total",
    "External writes whose outcome requires query-only reconciliation.",
    ("tool",),
)
APPROVAL_WAIT = Histogram(
    "ekc_approval_wait_seconds", "Approval wait time.", ("outcome",), buckets=(1, 10, 60, 300, 900, 3600, 14400, 86400, 172800)
)
APPROVAL_SAFETY_VIOLATIONS = Counter(
    "ekc_approval_safety_violations_total",
    "Detected attempts to execute an external-write approval outside its safety invariant.",
)
BUDGET_CIRCUITS = Counter(
    "ekc_budget_circuit_open_total", "Budget circuit openings.", ("scope",)
)
BUDGET_REJECTIONS = Counter(
    "ekc_budget_rejections_total",
    "Provider calls rejected before execution by a budget scope.",
    ("scope", "reason"),
)
PROVIDER_CIRCUITS = Counter(
    "ekc_provider_circuit_transitions_total", "Provider circuit transitions.", ("provider", "model", "state")
)
PROVIDER_FAILOVERS = Counter(
    "ekc_provider_failovers_total", "Provider failovers.", ("primary", "fallback", "reason")
)
PROVIDER_METADATA_HEALTH = Gauge(
    "ekc_provider_metadata_health",
    "Latest provider metadata health result (1 healthy, 0 unhealthy).",
    ("provider", "model", "capability"),
)
RERANK_DEGRADES = Counter(
    "ekc_rerank_degraded_total", "Reranker failures that fell back to RRF order.", ("outcome",)
)
WORKER_JOBS = Counter(
    "ekc_worker_jobs_total", "Worker jobs by type and outcome.", ("job_type", "outcome")
)
WORKER_DURATION = Histogram(
    "ekc_worker_job_duration_seconds", "Worker job duration.", ("job_type", "outcome"), buckets=_LATENCY_BUCKETS
)
WORKER_RETRIES = Counter(
    "ekc_worker_retries_total", "Worker retries by job type.", ("job_type",)
)
WORKER_QUEUE_BACKLOG = Gauge(
    "ekc_worker_queue_backlog",
    "Current number of jobs waiting in a worker queue.",
    ("queue",),
)
WORKER_QUEUE_OLDEST_AGE = Gauge(
    "ekc_worker_queue_oldest_age_seconds",
    "Age of the oldest waiting job in a worker queue.",
    ("queue",),
)
MODEL_COST_USD = Counter(
    "ekc_model_cost_usd_total",
    "Metered model cost by purpose and terminal outcome.",
    ("purpose", "outcome"),
)
OLDEST_PENDING_APPROVAL = Gauge(
    "ekc_oldest_pending_approval_seconds",
    "Age of the oldest pending external-write approval, or zero when none are pending.",
)
BACKUP_LAST_SUCCESS = Gauge(
    "ekc_backup_last_success_unixtime", "Unix timestamp for the most recent successful backup."
)
RESTORE_DRILL_LAST_SUCCESS = Gauge(
    "ekc_restore_drill_last_success_unixtime", "Unix timestamp for the most recent restore drill."
)
RECOVERY_DURATION = Gauge(
    "ekc_recovery_duration_seconds",
    "Duration of the most recent completed recovery operation.",
    ("operation",),
)


def _label(value: object, *, default: str = "unknown", limit: int = 96) -> str:
    raw = str(value or default).strip().replace("\n", " ")
    if not raw or _UUID_RE.search(raw):
        return default
    return raw[:limit]


def _route_label(route: object) -> str:
    raw = str(route or "").strip()
    if not raw or "?" in raw or _UUID_RE.search(raw):
        return "unmatched"
    return _label(raw, default="unmatched", limit=160)


def status_class(status_code: int) -> str:
    return f"{max(0, int(status_code)) // 100}xx"


def observe_http(*, route: str, method: str, status_code: int, duration_seconds: float, outcome: str) -> None:
    safe_route = _route_label(route)
    safe_method = _label(method.upper(), default="GET", limit=12)
    HTTP_REQUESTS.labels(safe_route, safe_method, status_class(status_code)).inc()
    HTTP_DURATION.labels(safe_route, safe_method, _label(outcome)).observe(max(0.0, duration_seconds))
    if outcome in {"client_disconnected", "stream_error"}:
        observe_sse_interruption(surface="http", reason=outcome)


def observe_provider(*, provider: str, model: str, capability: str, purpose: str, outcome: str, duration_seconds: float) -> None:
    labels = (
        _label(provider),
        _label(model),
        _label(capability),
        _label(purpose),
        _label(outcome),
    )
    PROVIDER_REQUESTS.labels(*labels).inc()
    PROVIDER_DURATION.labels(*labels).observe(max(0.0, duration_seconds))


def observe_provider_attempt(
    *,
    provider: str,
    model: str,
    capability: str,
    purpose: str,
    outcome: str,
) -> None:
    PROVIDER_ATTEMPTS.labels(
        _label(provider),
        _label(model),
        _label(capability),
        _label(purpose),
        _label(outcome),
    ).inc()


def observe_provider_retry(
    *,
    provider: str,
    model: str,
    capability: str,
    purpose: str,
    reason: str,
) -> None:
    PROVIDER_RETRIES.labels(
        _label(provider),
        _label(model),
        _label(capability),
        _label(purpose),
        _label(reason),
    ).inc()


def observe_rag(
    *, outcome: str, duration_seconds: float, first_token_seconds: float | None = None
) -> None:
    safe_outcome = _label(outcome)
    RAG_REQUESTS.labels(safe_outcome).inc()
    RAG_DURATION.labels(safe_outcome).observe(max(0.0, duration_seconds))
    if first_token_seconds is not None:
        RAG_TTFT.labels(safe_outcome).observe(max(0.0, first_token_seconds))
    if outcome in {"client_disconnected", "error", "stream_error"}:
        observe_sse_interruption(surface="rag", reason=safe_outcome)


def observe_sse_interruption(*, surface: str, reason: str) -> None:
    """Count stream interruptions without putting routes or exception text in labels."""
    SSE_INTERRUPTION.labels(_label(surface), _label(reason)).inc()


def observe_tool(
    *, tool: str, mode: str, outcome: str, duration_seconds: float
) -> None:
    labels = (_label(tool), _label(mode), _label(outcome))
    TOOL_EXECUTIONS.labels(*labels).inc()
    TOOL_DURATION.labels(*labels).observe(max(0.0, duration_seconds))


def observe_external_write_indeterminate(*, tool: str) -> None:
    """Record the first transition into a write outcome that cannot be retried."""
    EXTERNAL_WRITE_INDETERMINATE.labels(_label(tool)).inc()


def observe_approval_wait(*, outcome: str, duration_seconds: float) -> None:
    APPROVAL_WAIT.labels(_label(outcome)).observe(max(0.0, duration_seconds))


def observe_ingest_quality(outcome: str) -> None:
    INGEST_QUALITY_RESULTS.labels(_label(outcome)).inc()


def observe_ingest_governance(outcome: str) -> None:
    INGEST_GOVERNANCE_RESULTS.labels(_label(outcome)).inc()


def observe_ingest_pii(entity_type: str, count: int) -> None:
    if count > 0:
        INGEST_PII_ENTITIES.labels(_label(entity_type), "redacted").inc(count)


def set_ingest_governance_backlog(
    *,
    review_count: int,
    review_oldest_seconds: float,
    scan_pending: int,
    failed_indexed: int,
) -> None:
    INGEST_REVIEW_QUEUE.set(max(0, review_count))
    INGEST_REVIEW_OLDEST.set(max(0.0, review_oldest_seconds))
    INGEST_SCAN_PENDING.set(max(0, scan_pending))
    INGEST_FAILED_INDEXED.set(max(0, failed_indexed))


def observe_approval_safety_violation() -> None:
    """Record an invariant breach without adding user-controlled metric labels."""
    APPROVAL_SAFETY_VIOLATIONS.inc()


def observe_budget_circuit(scope: str, *, reason: str = "limit_exceeded") -> None:
    """Keep the legacy circuit metric and expose every rejected reservation explicitly."""
    safe_scope = _label(scope)
    safe_reason = _label(reason)
    BUDGET_CIRCUITS.labels(safe_scope).inc()
    BUDGET_REJECTIONS.labels(safe_scope, safe_reason).inc()


def observe_worker_job(*, job_type: str, outcome: str, duration_seconds: float) -> None:
    labels = (_label(job_type), _label(outcome))
    WORKER_JOBS.labels(*labels).inc()
    WORKER_DURATION.labels(*labels).observe(max(0.0, duration_seconds))


def observe_worker_retry(*, job_type: str) -> None:
    WORKER_RETRIES.labels(_label(job_type)).inc()


def set_worker_queue_backlog(count: int, *, queue: str = "default") -> None:
    WORKER_QUEUE_BACKLOG.labels(_label(queue)).set(max(0, int(count)))


def set_worker_queue_oldest_age(age_seconds: float, *, queue: str = "default") -> None:
    WORKER_QUEUE_OLDEST_AGE.labels(_label(queue)).set(max(0.0, float(age_seconds)))


def observe_rerank_degraded(*, outcome: str) -> None:
    RERANK_DEGRADES.labels(_label(outcome)).inc()


def observe_model_cost(*, purpose: str, outcome: str, cost_usd: float) -> None:
    if cost_usd < 0:
        return
    MODEL_COST_USD.labels(_label(purpose), _label(outcome)).inc(cost_usd)


def set_provider_metadata_health(
    *, provider: str, model: str, capability: str, healthy: bool
) -> None:
    PROVIDER_METADATA_HEALTH.labels(
        _label(provider), _label(model), _label(capability)
    ).set(1 if healthy else 0)


def set_oldest_pending_approval(age_seconds: float) -> None:
    OLDEST_PENDING_APPROVAL.set(max(0.0, age_seconds))


def set_backup_last_success(timestamp: float) -> None:
    BACKUP_LAST_SUCCESS.set(max(0.0, timestamp))


def set_restore_drill_last_success(timestamp: float) -> None:
    RESTORE_DRILL_LAST_SUCCESS.set(max(0.0, timestamp))


def set_recovery_duration(duration_seconds: float, *, operation: str = "restore_drill") -> None:
    RECOVERY_DURATION.labels(_label(operation)).set(max(0.0, float(duration_seconds)))


def metrics_payload() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST


_worker_metrics_started = False


def start_worker_metrics(port: int) -> None:
    global _worker_metrics_started
    if _worker_metrics_started:
        return
    start_http_server(int(port), addr="0.0.0.0")
    _worker_metrics_started = True
