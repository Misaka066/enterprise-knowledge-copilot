#!/usr/bin/env bash
# Configure one private provider proxy for timeout or connection-reset tests.
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: configure-toxiproxy.sh [--api URL] [--mode clean|latency|reset] [--latency-ms N]
USAGE
}

api_url="${TOXIPROXY_API_URL:-http://127.0.0.1:8474}"
mode=clean
latency_ms=6000
while [[ $# -gt 0 ]]; do
  case "$1" in
    --api) api_url="$2"; shift 2 ;;
    --mode) mode="$2"; shift 2 ;;
    --latency-ms) latency_ms="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'ERROR: unknown argument: %s\n' "$1" >&2; exit 1 ;;
  esac
done
[[ "$mode" =~ ^(clean|latency|reset)$ ]] || { printf 'ERROR: invalid mode\n' >&2; exit 1; }
[[ "$latency_ms" =~ ^[0-9]+$ ]] || { printf 'ERROR: latency must be an integer\n' >&2; exit 1; }
command -v curl >/dev/null 2>&1 || { printf 'ERROR: curl is required\n' >&2; exit 1; }

curl --fail --silent --show-error -X DELETE "$api_url/proxies/provider" >/dev/null 2>&1 || true
curl --fail --silent --show-error -X POST "$api_url/proxies" \
  -H 'Content-Type: application/json' \
  --data '{"name":"provider","listen":"0.0.0.0:8666","upstream":"provider-mock:8080"}' >/dev/null

case "$mode" in
  latency)
    curl --fail --silent --show-error -X POST "$api_url/proxies/provider/toxics" \
      -H 'Content-Type: application/json' \
      --data "{\"name\":\"provider-latency\",\"type\":\"latency\",\"stream\":\"downstream\",\"attributes\":{\"latency\":$latency_ms,\"jitter\":0}}" >/dev/null
    ;;
  reset)
    curl --fail --silent --show-error -X POST "$api_url/proxies/provider/toxics" \
      -H 'Content-Type: application/json' \
      --data '{"name":"provider-reset","type":"reset_peer","stream":"downstream","attributes":{}}' >/dev/null
    ;;
esac

printf 'Toxiproxy provider scenario configured: %s\n' "$mode"
