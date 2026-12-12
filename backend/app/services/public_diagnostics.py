"""Remove platform-only telemetry at the response boundary, including replayed events."""

_PRIVATE = frozenset(
    {
        "_timing",
        "duration_ms",
        "total_duration_ms",
        "total_latency_ms",
        "latency_ms",
        "provider_output_span_ms",
        "provider_token_out",
        "provider_performance_by_purpose",
        "provider_ttft_reason",
        "provider_tpot_reason",
        "provider_timing_basis",
        "usage_source",
        "ttft_ms",
        "provider_ttft_ms",
        "provider_tpot_ms",
        "model_cost",
        "cost",
        "cost_usd",
        "invocations",
        "failover_events",
        "failover_count",
        "stages",
        "model_calls",
        "call_limit",
        "calls_by_purpose",
        "corrections",
        "token_in",
        "token_out",
        "route_id",
    }
)
_PUBLIC_EXECUTION = frozenset(
    {
        "answer_origin",
        "path",
        "verification_mode",
        "claims_total",
        "claims_supported",
        "coverage",
        "degraded_reason",
        "question_resolution",
    }
)


def public_payload(value):
    if isinstance(value, list):
        return [public_payload(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in _PRIVATE:
            continue
        if key == "execution":
            fields = (
                {
                    name: field
                    for name, field in item.items()
                    if name in _PUBLIC_EXECUTION and isinstance(field, (str, int, float, bool))
                }
                if isinstance(item, dict)
                else {}
            )
            if fields:
                result[key] = fields
        else:
            result[key] = public_payload(item)
    return result
