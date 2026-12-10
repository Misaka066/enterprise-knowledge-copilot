#!/usr/bin/env bash
# K6_REAL_PROVIDER is a cost guard only; it never selects a backend Provider.
set -euo pipefail

# The caller may have left HTTP debugging enabled in their shell. k6 prints
# login form bodies and Authorization headers in that mode, so never forward it.
case "${K6_HTTP_DEBUG:-}" in
  ""|0|false) ;;
  *) printf 'ERROR: K6_HTTP_DEBUG is forbidden because HTTP traces can expose credentials\n' >&2; exit 1 ;;
esac
unset K6_HTTP_DEBUG

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)"

command -v k6 >/dev/null 2>&1 || { printf 'ERROR: k6 is required\n' >&2; exit 1; }
for key in K6_BASE_URL K6_EMAIL K6_PASSWORD K6_KB_ID; do
  [[ -n "${!key:-}" ]] || { printf 'ERROR: %s is required\n' "$key" >&2; exit 1; }
done
export K6_PROFILE_DURATION="${K6_PROFILE_DURATION:-${K6_DURATION:-30m}}"
export K6_MAX_STREAM_CALLS_PER_VU="${K6_MAX_STREAM_CALLS_PER_VU:-30}"
export K6_STREAM_VUS="${K6_STREAM_VUS:-10}"
export K6_AUTH_STRATEGY="${K6_AUTH_STRATEGY:-per_vu}"
if [[ "$K6_PROFILE_DURATION" != 30m && "${K6_ALLOW_SHORT_PROFILE:-0}" != 1 ]]; then
  printf 'ERROR: target profile duration must remain 30m (K6_ALLOW_SHORT_PROFILE=1 enables a shorter smoke profile)\n' >&2
  exit 1
fi

measure_python="${K6_PYTHON:-$REPO_ROOT/backend/.venv/bin/python}"
if [[ ! -x "$measure_python" ]]; then
  measure_python="$(command -v python3)"
fi
report_dir="${K6_REPORT_DIR:-$REPO_ROOT/.runtime/loadtests}"
mkdir -p "$report_dir"
report_dir="$(CDPATH= cd -- "$report_dir" && pwd)"
report_stem="$report_dir/k6-small-team-$(date -u +%Y%m%dT%H%M%SZ)-$$"
report="$report_stem.json"
export K6_RUN_MANIFEST="$report_stem.manifest.json"
export K6_FLOW_REPORT="$report_stem.flows.json"

if [[ "${K6_STREAM_DRIVER:-buffered}" == real_sse ]]; then
  for key in K6_PERFORMANCE_WORKSPACE_ID K6_PERFORMANCE_USER_ID K6_COST_BOUNDS K6_PERFORMANCE_PILOT_REPORT; do
    [[ -n "${!key:-}" ]] || { printf 'ERROR: %s is required for real_sse\n' "$key" >&2; exit 1; }
  done
  [[ "$K6_PROFILE_DURATION" == 30m && "${K6_LOGIN_VUS:-50}" == 50 && "${K6_READONLY_RPS:-50}" == 50 && "$K6_STREAM_VUS" == 10 ]] || {
    printf 'ERROR: real_sse acceptance requires 30m, 50 login VUs, 50 read-only RPS and 10 SSE slots\n' >&2; exit 1;
  }
  "$measure_python" "$REPO_ROOT/backend/scripts/performance_streams.py" \
    --workspace-id "$K6_PERFORMANCE_WORKSPACE_ID" --user-id "$K6_PERFORMANCE_USER_ID" \
    --kb-id "$K6_KB_ID" --cost-bounds "$K6_COST_BOUNDS" --output "$report_stem.preflight.json"
  "$measure_python" "$REPO_ROOT/backend/scripts/performance_streams.py" --k6-manifest --output "$K6_RUN_MANIFEST"
  unset K6_DURATION
  exec "$measure_python" "$REPO_ROOT/backend/scripts/performance_coordinator.py" \
    --stem "$report_stem" --k6-script "$REPO_ROOT/infra/loadtests/small-team.js"
fi

# No app/.env imports or network calls. Count BOTH streams in every iteration.
# Runtime snapshots are allowlisted, and absent/unverified evidence stays so.
"$measure_python" "$REPO_ROOT/backend/scripts/measure_streams.py" --k6-manifest "$K6_RUN_MANIFEST"

# K6_DURATION is a k6 built-in override that replaces all custom scenarios.
# Accept it as a legacy runner input, but never forward it to k6 itself.
unset K6_DURATION
k6_exit=0
k6 run --no-usage-report --summary-export "$report" "$REPO_ROOT/infra/loadtests/small-team.js" || k6_exit=$?
[[ ! -f "$report" ]] || printf 'k6 report: %s\n' "$report"
[[ ! -f "$K6_FLOW_REPORT" ]] || printf 'flow counts and timings: %s\n' "$K6_FLOW_REPORT"
printf 'run manifest: %s\n' "$K6_RUN_MANIFEST"
exit "$k6_exit"
