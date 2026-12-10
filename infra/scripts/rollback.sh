#!/usr/bin/env bash
# Application rollback switches the proxy and worker only; it never runs Alembic downgrade.
set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

usage() {
  cat <<'USAGE'
Usage: rollback.sh --env-file FILE [--state-dir DIR]
USAGE
}

env_file=""
state_dir="$REPO_ROOT/.runtime/production"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file) env_file="$2"; shift 2 ;;
    --state-dir) state_dir="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[[ -n "$env_file" ]] || { usage >&2; die "env file is required"; }
[[ -f "$state_dir/active-color" && -f "$state_dir/rollback-color" && -f "$state_dir/rollback-release.json" ]] \
  || die "no rollback state is available"

current_color="$(tr -d '[:space:]' < "$state_dir/active-color")"
rollback_color="$(tr -d '[:space:]' < "$state_dir/rollback-color")"
[[ "$current_color" =~ ^(blue|green)$ && "$rollback_color" =~ ^(blue|green)$ && "$current_color" != "$rollback_color" ]] \
  || die "invalid rollback color state"
load_release_manifest "$state_dir/current-release.json"
rollback_runtime="$state_dir/rollback-runtime.json"
write_application_rollback_manifest "$state_dir/rollback-release.json" "$state_dir/current-release.json" "$rollback_runtime"
load_release_manifest "$rollback_runtime"
EKC_ENV_FILE="$env_file"
CADDY_CONFIG_DIR="$state_dir"
export EKC_ENV_FILE CADDY_CONFIG_DIR
load_caddy_settings "$env_file"
cp "$state_dir/current-release.json" "$state_dir/current-release.before.json"
activate_caddy_release || die 'current security proxy could not be verified before application rollback'

# 评测消费者不得跨版本并行；任一后续失败恢复原消费者，避免静默无人消费。
evaluation_switched=false
restore_evaluation_consumer() {
  local code="${1:-$?}"
  if [[ "$evaluation_switched" != true && -n "${current_color}" ]]; then
    if ! stop_evaluation_worker "${rollback_color}"; then
      echo "ERROR: target evaluation consumer could not stop; refusing concurrent recovery" >&2
      return 1
    fi
    restore_active_color "${current_color}" "${rollback_color}" "$state_dir" || echo "ERROR: active release recovery failed" >&2
  fi
  return "$code"
}
trap restore_evaluation_consumer EXIT
[[ -z "${current_color}" ]] || stop_evaluation_worker "${current_color}"

# A prior color should remain up through the rollback window, but a manual
# restart must still be recoverable. Pull it from the pinned prior manifest
# and prove both application containers before moving any traffic.
production_compose --profile "$rollback_color" up -d \
  "backend-$rollback_color" "frontend-$rollback_color"
wait_for_backend_ready "backend-$rollback_color"
smoke_frontend_backend "frontend-$rollback_color" "backend-$rollback_color"

current_caddy="$state_dir/Caddyfile"
previous_caddy="$state_dir/Caddyfile.rollback-before"
tmp_caddy="$(mktemp "$state_dir/.Caddyfile.rollback.XXXXXX")"
trap 'code=$?; rm -f -- "$tmp_caddy"; restore_evaluation_consumer "$code"' EXIT
render_caddy_config "backend-$rollback_color" "frontend-$rollback_color" "$tmp_caddy"
docker run --rm --network none \
  --env "CADDY_SITE_ADDRESS=$CADDY_SITE_ADDRESS" \
  --env "ACME_EMAIL=$ACME_EMAIL" \
  -v "$tmp_caddy:/etc/caddy/Caddyfile:ro" \
  "$CADDY_IMAGE" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
cp "$current_caddy" "$previous_caddy"
mv "$tmp_caddy" "$current_caddy"
tmp_caddy=""
if ! production_compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile; then
  mv "$previous_caddy" "$current_caddy"
  production_compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile || true
  die "Caddy rollback reload failed; current release remains active"
fi
smoke_public_https "$CADDY_SITE_ADDRESS"

if [[ -n "$(production_compose ps -q "worker-$current_color")" ]]; then
  production_compose stop "worker-$current_color"
fi
production_compose --profile "$rollback_color" up -d "worker-$rollback_color"
verify_running_release_image "worker-$rollback_color"
start_evaluation_worker "$rollback_color" || die "evaluation worker heartbeat unavailable"
cp "$rollback_runtime" "$state_dir/current-release.json"
printf '%s\n' "$rollback_color" > "$state_dir/active-color"
python3 - "$state_dir/evidence/rollback-$(date +%Y%m%dT%H%M%SZ).json" "$rollback_color" "$RELEASE_GIT_SHA" <<'PY'
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

Path(sys.argv[1]).write_text(json.dumps({
    "completed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    "active_color": sys.argv[2],
    "release_git_sha": sys.argv[3],
    "database_action": "no_alembic_downgrade",
}, indent=2) + "\n", encoding="utf-8")
PY
evaluation_switched=true
printf 'Rolled application traffic back to %s. Database migrations were not downgraded.\n' "$rollback_color"
