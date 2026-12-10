#!/usr/bin/env bash
# Run a supplied integration assertion against WireMock/Toxiproxy fault modes.
set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

usage() {
  cat <<'USAGE'
Usage: run-fault-injection.sh --scenario SCENARIO --command COMMAND

Scenarios:
  429 | 5xx | disconnect | timeout
  redis-unavailable | database-unavailable | duplicate-request
  sse-disconnect | worker-crash | clamav-unavailable
  ocr-timeout | embedding-timeout | version-switch-failure

Start the target color with:
  docker compose -f infra/compose/production.yml -f infra/compose/fault-injection.yml --profile blue up -d

The command runs with FAULT_PROVIDER_BASE_URL set to the OpenAI-compatible
endpoint to configure for the test. It must assert retries, circuit/failover
metrics and the no-retry boundary after an SSE delta.
USAGE
}

scenario=""
command_to_run=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --scenario) scenario="$2"; shift 2 ;;
    --command) command_to_run="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'ERROR: unknown argument: %s\n' "$1" >&2; exit 1 ;;
  esac
done
[[ "$scenario" =~ ^(429|5xx|disconnect|timeout|redis-unavailable|database-unavailable|duplicate-request|sse-disconnect|worker-crash|clamav-unavailable|ocr-timeout|embedding-timeout|version-switch-failure)$ ]] || { usage >&2; exit 1; }
[[ -n "$command_to_run" ]] || { usage >&2; exit 1; }

case "$scenario" in
  429|5xx|disconnect)
    "$SCRIPT_DIR/configure-toxiproxy.sh" --mode clean
    export FAULT_PROVIDER_BASE_URL="http://toxiproxy:8666/$scenario/v1"
    ;;
  timeout)
    "$SCRIPT_DIR/configure-toxiproxy.sh" --mode latency --latency-ms 6000
    export FAULT_PROVIDER_BASE_URL="http://toxiproxy:8666/v1"
    ;;
  redis-unavailable)
    export FAULT_REDIS_URL="redis://127.0.0.1:1/0"
    ;;
  database-unavailable)
    export FAULT_DATABASE_URL="postgresql+asyncpg://fault:fault@127.0.0.1:1/fault"
    ;;
  duplicate-request)
    export FAULT_REQUEST_REPETITIONS="2"
    export FAULT_IDEMPOTENCY_KEY="fault-$(date +%s)-$$"
    ;;
  sse-disconnect)
    export FAULT_CLIENT_DISCONNECT_AFTER_EVENTS="1"
    ;;
  worker-crash)
    export FAULT_WORKER_INTERRUPT_AFTER_HEARTBEATS="1"
    ;;
  clamav-unavailable)
    export FAULT_CLAMAV_HOST="127.0.0.1"
    export FAULT_CLAMAV_PORT="1"
    ;;
  ocr-timeout)
    "$SCRIPT_DIR/configure-toxiproxy.sh" --mode latency --latency-ms 6000
    export FAULT_OCR_BASE_URL="http://toxiproxy:8666/v1"
    ;;
  embedding-timeout)
    "$SCRIPT_DIR/configure-toxiproxy.sh" --mode latency --latency-ms 6000
    export FAULT_EMBEDDING_BASE_URL="http://toxiproxy:8666/v1"
    ;;
  version-switch-failure)
    export FAULT_VERSION_SWITCH_ROLLBACK="1"
    ;;
esac
export FAULT_SCENARIO="$scenario"
sh -ec "$command_to_run"
