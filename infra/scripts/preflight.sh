#!/usr/bin/env bash
# Validate a production release before it can touch application containers.
set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

usage() {
  cat <<'USAGE'
Usage: preflight.sh --env-file FILE --manifest FILE [--require-rollback] [--skip-pull]
USAGE
}

env_file=""
manifest=""
require_rollback=false
skip_pull=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file) env_file="$2"; shift 2 ;;
    --manifest) manifest="$2"; shift 2 ;;
    --require-rollback) require_rollback=true; shift ;;
    --skip-pull) skip_pull=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[[ -n "$env_file" && -n "$manifest" ]] || { usage >&2; die "env file and manifest are required"; }
[[ -f "$env_file" ]] || die "deployment environment file does not exist: $env_file"

if local_rehearsal; then
  load_release_manifest "$manifest"
  docker image inspect "$EKC_BACKEND_IMAGE" "$EKC_FRONTEND_IMAGE" >/dev/null
  check_caddy_security_image "$CADDY_IMAGE"
  echo 'Local isolated image preflight passed; public DNS, ACME and registry preflight not executed.'
  exit 0
fi

for command in docker python3 restic sha256sum getent curl; do
  require_command "$command"
done

for key in \
  POSTGRES_PASSWORD GRAFANA_ADMIN_PASSWORD ALERT_WEBHOOK_URL JWT_SECRET \
  PROVIDER_CREDENTIALS_ENCRYPTION_KEY AGENT_EXECUTION_ENCRYPTION_KEY \
  RESTIC_REPOSITORY RESTIC_PASSWORD_FILE CADDY_SITE_ADDRESS ACME_EMAIL \
  UPLOAD_ENCRYPTION_AT_REST_CONFIRMED; do
  require_env_value "$env_file" "$key"
done
encryption_confirmed="$(dotenv_value "$env_file" UPLOAD_ENCRYPTION_AT_REST_CONFIRMED)"
[[ "$encryption_confirmed" == "true" ]] \
  || die "UPLOAD_ENCRYPTION_AT_REST_CONFIRMED must be true"

load_caddy_settings "$env_file"
getent hosts "$CADDY_SITE_ADDRESS" >/dev/null \
  || die "CADDY_SITE_ADDRESS does not resolve on this host"

alert_webhook="$(dotenv_value "$env_file" ALERT_WEBHOOK_URL)"
[[ "$alert_webhook" =~ ^https?:// ]] || die "ALERT_WEBHOOK_URL must be an HTTP(S) endpoint"
restic_password_file="$(dotenv_value "$env_file" RESTIC_PASSWORD_FILE)"
[[ -r "$restic_password_file" ]] || die "RESTIC_PASSWORD_FILE is not readable by this host"

load_release_manifest "$manifest"
[[ "$(uname -s)" == Linux && "$(uname -m)" == x86_64 ]] || die "formal acceptance requires Linux amd64"
if [[ "$require_rollback" == true ]]; then
  rollback_backend="$(manifest_value "$manifest" "rollback.backend")" \
    || die "an existing deployment requires pinned rollback images"
  rollback_frontend="$(manifest_value "$manifest" "rollback.frontend")" \
    || die "an existing deployment requires pinned rollback images"
  is_pinned_image "$rollback_backend" || die "rollback backend image must be pinned by digest"
  is_pinned_image "$rollback_frontend" || die "rollback frontend image must be pinned by digest"
fi

EKC_ENV_FILE="$env_file"
export EKC_ENV_FILE
production_compose config --quiet

if [[ "$skip_pull" != true ]]; then
  docker pull "$EKC_BACKEND_IMAGE" >/dev/null
  docker pull "$EKC_FRONTEND_IMAGE" >/dev/null
  production_compose pull postgres redis clamav caddy prometheus grafana alertmanager >/dev/null
fi

check_runtime_contract_image() {
  local image="$1"
  [[ "$(docker image inspect --format '{{.Config.User}}' "$image")" == 10001:10001 ]] || die 'application image does not default to UID/GID 10001'
  [[ "$(docker image inspect --format '{{.Architecture}}' "$image")" == amd64 ]] || die 'application image is not amd64'
  docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges:true --entrypoint python "$image" -c \
    'from pathlib import Path; assert any(Path("/app/alembic/versions").glob("*0051*.py")), "0051 budget contract is absent"'
}
check_runtime_contract_image "$EKC_BACKEND_IMAGE"
check_frontend_contract_image() {
  local image="$1"
  [[ "$(docker image inspect --format '{{.Config.User}}' "$image")" == 10001:10001 ]] || die 'frontend image does not default to UID/GID 10001'
  [[ "$(docker image inspect --format '{{.Architecture}}' "$image")" == amd64 ]] || die 'frontend image is not amd64'
  docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges:true --entrypoint node "$image" -e \
    'if(process.getuid()!==10001 || process.getgid()!==10001) process.exit(1)'
}
check_frontend_contract_image "$EKC_FRONTEND_IMAGE"
check_caddy_security_image "$CADDY_IMAGE"
if [[ "$require_rollback" == true ]]; then
  [[ "$skip_pull" == true ]] || docker pull "$rollback_backend" >/dev/null
  check_runtime_contract_image "$rollback_backend"
  [[ "$skip_pull" == true ]] || docker pull "$rollback_frontend" >/dev/null
  check_frontend_contract_image "$rollback_frontend"
fi

printf 'Preflight passed for release %s (Alembic %s).\n' "$RELEASE_GIT_SHA" "$RELEASE_ALEMBIC_REVISION"
