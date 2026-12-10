#!/usr/bin/env bash
# Single-host blue/green deploy: backup, additive migration, smoke, proxy flip, worker start.
set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

usage() {
  cat <<'USAGE'
Usage: deploy-blue-green.sh --env-file FILE --manifest FILE [--state-dir DIR] [--observe-seconds SECONDS]
USAGE
}

env_file=""
manifest=""
state_dir="$REPO_ROOT/.runtime/production"
observe_seconds=900
while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file) env_file="$2"; shift 2 ;;
    --manifest) manifest="$2"; shift 2 ;;
    --state-dir) state_dir="$2"; shift 2 ;;
    --observe-seconds) observe_seconds="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[[ -n "$env_file" && -n "$manifest" ]] || { usage >&2; die "env file and manifest are required"; }
[[ "$observe_seconds" =~ ^[0-9]+$ ]] || die "observe seconds must be a non-negative integer"
mkdir -p "$state_dir/evidence"

active_color=""
if [[ -f "$state_dir/active-color" ]]; then
  active_color="$(tr -d '[:space:]' < "$state_dir/active-color")"
  [[ "$active_color" == blue || "$active_color" == green ]] || die "invalid active color state"
fi

preflight_args=(--env-file "$env_file" --manifest "$manifest")
if [[ -n "$active_color" ]]; then
  preflight_args+=(--require-rollback)
fi
"$SCRIPT_DIR/preflight.sh" "${preflight_args[@]}"
load_release_manifest "$manifest"
EKC_ENV_FILE="$env_file"
EKC_STATE_DIR="$state_dir"
export EKC_ENV_FILE EKC_STATE_DIR
load_caddy_settings "$env_file"

if [[ "$active_color" == blue ]]; then
  target_color=green
elif [[ "$active_color" == green ]]; then
  target_color=blue
else
  target_color=blue
fi

if [[ -n "$active_color" && -f "$state_dir/current-release.json" ]]; then
  write_application_rollback_manifest "$state_dir/current-release.json" "$manifest" "$state_dir/rollback-release.json"
  cp "$state_dir/current-release.json" "$state_dir/current-release.before.json"
  printf '%s\n' "$active_color" > "$state_dir/rollback-color"
fi

# Shared dependencies come up before the backup. Prometheus, Grafana and
# Alertmanager remain private networks in production.yml.
if local_rehearsal; then production_compose up -d postgres redis; else production_compose up -d postgres redis prometheus grafana alertmanager; fi
initialize_uploads_permissions
"$SCRIPT_DIR/backup.sh" --env-file "$env_file" --manifest "$manifest"

# Upgrade core infrastructure while the existing application is still active.
# Subsequent application failures must retain these verified security fixes.
if ! local_rehearsal; then production_compose up -d --wait clamav; fi
if [[ -n "$active_color" ]]; then
  CADDY_CONFIG_DIR="$state_dir"
  export CADDY_CONFIG_DIR
  activate_caddy_release false || die 'core proxy upgrade failed; application switch has not started'
  write_application_rollback_manifest "$state_dir/current-release.before.json" "$manifest" "$state_dir/current-release.before.json"
  cp "$state_dir/current-release.before.json" "$state_dir/current-release.json"
fi

# 评测消费者不得跨版本并行；任一后续失败恢复原消费者，避免静默无人消费。
evaluation_switched=false
restore_evaluation_consumer() {
  local code="${1:-$?}"
  if [[ "$evaluation_switched" != true && -n "${active_color}" ]]; then
    if ! stop_evaluation_worker "${target_color}"; then
      echo "ERROR: target evaluation consumer could not stop; refusing concurrent recovery" >&2
      return 1
    fi
    restore_active_color "${active_color}" "${target_color}" "$state_dir" || echo "ERROR: active release recovery failed" >&2
  fi
  return "$code"
}
trap restore_evaluation_consumer EXIT
if [[ -n "$active_color" ]] && [[ -n "$(production_compose ps -q "worker-$active_color")" ]]; then
  production_compose stop "worker-$active_color"
fi
[[ -z "${active_color}" ]] || stop_evaluation_worker "${active_color}"

# Only additive migrations are allowed in this release path. The deployment
# runbook requires contract migrations to be a later, independent release.
production_compose --profile migration run --rm migrate
production_compose --profile "$target_color" up -d \
  "backend-$target_color" "frontend-$target_color"
wait_for_backend_ready "backend-$target_color"
smoke_frontend_backend "frontend-$target_color" "backend-$target_color"

tmp_caddy="$(mktemp "$state_dir/.Caddyfile.XXXXXX")"
previous_caddy="$state_dir/Caddyfile.previous"
current_caddy="$state_dir/Caddyfile"
cleanup_caddy_tmp() { rm -f -- "$tmp_caddy"; }
trap 'code=$?; cleanup_caddy_tmp; restore_evaluation_consumer "$code"' EXIT
render_caddy_config "backend-$target_color" "frontend-$target_color" "$tmp_caddy"
docker run --rm --network none \
  --env "CADDY_SITE_ADDRESS=$CADDY_SITE_ADDRESS" \
  --env "ACME_EMAIL=$ACME_EMAIL" \
  -v "$tmp_caddy:/etc/caddy/Caddyfile:ro" \
  "$CADDY_IMAGE" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
if [[ -f "$current_caddy" ]]; then
  cp "$current_caddy" "$previous_caddy"
fi
mv "$tmp_caddy" "$current_caddy"
tmp_caddy=""
CADDY_CONFIG_DIR="$state_dir"
export CADDY_CONFIG_DIR
if ! activate_caddy_release; then
  [[ -f "$previous_caddy" ]] && mv "$previous_caddy" "$current_caddy"
  activate_caddy_release || true
  die "Caddy activation failed; previous proxy configuration was restored"
fi
smoke_public_https "$CADDY_SITE_ADDRESS"
production_compose --profile "$target_color" up -d "worker-$target_color"
verify_running_release_image "worker-$target_color"
start_evaluation_worker "$target_color" || die "evaluation worker heartbeat unavailable"

if (( observe_seconds > 0 )); then
  deadline=$(( $(date +%s) + observe_seconds ))
  while (( $(date +%s) < deadline )); do
    production_compose exec -T "backend-$target_color" python -c \
      "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/ready', timeout=3).read()" >/dev/null \
      || die "new color failed readiness during SLO observation"
    sleep 30
  done
fi

cp "$manifest" "$state_dir/current-release.json"
printf '%s\n' "$target_color" > "$state_dir/active-color"
python3 - "$state_dir/evidence/deploy-$(date +%Y%m%dT%H%M%SZ).json" "$target_color" "$RELEASE_GIT_SHA" "$RELEASE_ALEMBIC_REVISION" <<'PY'
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

Path(sys.argv[1]).write_text(json.dumps({
    "completed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    "active_color": sys.argv[2],
    "release_git_sha": sys.argv[3],
    "alembic_revision": sys.argv[4],
}, indent=2) + "\n", encoding="utf-8")
PY
# 观察和状态记录均成功后，EXIT才可以跳过恢复旧代理及两类消费者。
evaluation_switched=true
printf 'Release %s is active on %s. Keep the prior color running through the rollback window.\n' \
  "$RELEASE_GIT_SHA" "$target_color"
