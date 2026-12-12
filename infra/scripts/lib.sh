#!/usr/bin/env bash
# Shared, deliberately small helpers for the single-host production scripts.
set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)"
PRODUCTION_COMPOSE="$REPO_ROOT/infra/compose/production.yml"
CADDY_TEMPLATE="$REPO_ROOT/infra/caddy/Caddyfile.template"

# 本地演练只允许隔离项目和临时状态目录；生产默认不读取这些覆盖项。
local_rehearsal() {
  [[ "${EKC_LOCAL_REHEARSAL:-}" == true ]] || return 1
  [[ "${EKC_LOCAL_PROJECT:-}" == ekc-local-release-* ]] || { echo 'invalid local project' >&2; exit 1; }
  [[ "${EKC_LOCAL_STATE:-}" == /tmp/ekc-local-release-* || "${EKC_LOCAL_STATE:-}" == /var/folders/*/ekc-local-release-* ]] || { echo 'invalid local state directory' >&2; exit 1; }
  return 0
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

manifest_value() {
  local manifest="$1"
  local dotted_key="$2"
  python3 - "$manifest" "$dotted_key" <<'PY'
import json
import sys
from pathlib import Path

try:
    value = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    for key in sys.argv[2].split("."):
        value = value[key]
except (OSError, ValueError, KeyError, TypeError):
    raise SystemExit(1)

if value is None:
    raise SystemExit(1)
if isinstance(value, (str, int, float)):
    print(value)
else:
    raise SystemExit(1)
PY
}

is_pinned_image() {
  if local_rehearsal; then [[ "$1" =~ ^sha256:[0-9a-f]{64}$ ]]; else [[ "$1" =~ ^[^[:space:]@]+@sha256:[0-9a-f]{64}$ ]]; fi
}

load_release_manifest() {
  local manifest="$1"
  [[ -f "$manifest" ]] || die "release manifest does not exist: $manifest"

  EKC_BACKEND_IMAGE="$(manifest_value "$manifest" "images.backend")" \
    || die "release manifest is missing images.backend"
  EKC_FRONTEND_IMAGE="$(manifest_value "$manifest" "images.frontend")" \
    || die "release manifest is missing images.frontend"
  EKC_WORKER_IMAGE="$(manifest_value "$manifest" "images.worker")" \
    || die "release manifest is missing images.worker"
  local evaluation_image
  evaluation_image="$(manifest_value "$manifest" "images.evaluation_worker" 2>/dev/null || true)"
  [[ -z "$evaluation_image" || "$evaluation_image" == "$EKC_BACKEND_IMAGE" ]] \
    || die "evaluation worker must share the backend immutable image"
  RELEASE_GIT_SHA="$(manifest_value "$manifest" "release.git_sha")" \
    || die "release manifest is missing release.git_sha"
  RELEASE_ALEMBIC_REVISION="$(manifest_value "$manifest" "alembic_revision")" \
    || die "release manifest is missing alembic_revision"
  RELEASE_CONFIG_VERSION="$(manifest_value "$manifest" "config_version")" \
    || die "release manifest is missing config_version"

  is_pinned_image "$EKC_BACKEND_IMAGE" || die "backend image must be pinned by digest"
  is_pinned_image "$EKC_FRONTEND_IMAGE" || die "frontend image must be pinned by digest"
  is_pinned_image "$EKC_WORKER_IMAGE" || die "worker image must be pinned by digest"
  [[ "$EKC_WORKER_IMAGE" == "$EKC_BACKEND_IMAGE" ]] \
    || die "production.yml currently requires worker and backend to share one immutable image"
  [[ "$RELEASE_GIT_SHA" =~ ^[0-9A-Za-z._-]{7,128}$ ]] || die "invalid release git SHA"
  [[ "$RELEASE_ALEMBIC_REVISION" =~ ^[0-9A-Za-z._-]{4,128}$ ]] || die "invalid Alembic revision"
  [[ -n "$RELEASE_CONFIG_VERSION" ]] || die "config version is empty"
  local name value key
  for name in postgres redis caddy clamav prometheus grafana alertmanager; do
    value="$(manifest_value "$manifest" "infrastructure_images.$name" 2>/dev/null || true)"
    if [[ -z "$value" ]] && local_rehearsal; then value="$(manifest_value "$REPO_ROOT/infra/security/infrastructure-images.json" "$name")"; fi
    [[ -n "$value" ]] || die "manifest is missing pinned infrastructure image: $name"
    if local_rehearsal; then [[ "$value" =~ (^|@)sha256:[0-9a-f]{64}$ ]] || die "invalid infrastructure digest"; else is_pinned_image "$value" || die "invalid infrastructure digest"; fi
    key="$(printf '%s' "$name" | tr '[:lower:]' '[:upper:]')_IMAGE"
    printf -v "$key" '%s' "$value"
    export "$key"
  done
  if ! local_rehearsal; then
    [[ "$(manifest_value "$manifest" runtime_contract.uid)" == 10001 && "$(manifest_value "$manifest" runtime_contract.gid)" == 10001 ]] || die "release must use UID/GID 10001"
    [[ "$(manifest_value "$manifest" runtime_contract.acceptance_purpose_revision)" == 20261105_0051 ]] || die "release must support both acceptance budget purposes"
    [[ "$(manifest_value "$manifest" runtime_contract.caddy_version)" == v2.11.7-security.2 ]] || die "release must require patched Caddy v2.11.7-security.2"
    [[ "$CLAMAV_IMAGE" == "$(manifest_value "$REPO_ROOT/infra/security/infrastructure-images.json" clamav)" ]] || die "release ClamAV image differs from the validated infrastructure lock"
  fi
  RELEASE_SOURCE_TREE_SHA256="$(manifest_value "$manifest" release.source_tree_sha256 2>/dev/null || true)"
  if ! local_rehearsal; then [[ "$RELEASE_SOURCE_TREE_SHA256" =~ ^[0-9a-f]{64}$ ]] || die "source tree SHA256 is missing or invalid"; fi
  RELEASE_IMAGE_DIGEST="${EKC_BACKEND_IMAGE##*@}"
  export EKC_BACKEND_IMAGE EKC_FRONTEND_IMAGE EKC_WORKER_IMAGE RELEASE_GIT_SHA RELEASE_ALEMBIC_REVISION RELEASE_CONFIG_VERSION RELEASE_IMAGE_DIGEST RELEASE_SOURCE_TREE_SHA256
}

check_caddy_security_image() {
  local image="$1" version
  if ! local_rehearsal; then
    [[ "$(docker image inspect --format '{{.Architecture}}' "$image")" == amd64 ]] || die 'Caddy image is not amd64'
  fi
  version="$(docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges:true --entrypoint caddy "$image" version)" \
    || die 'could not inspect Caddy security version'
  [[ "${version%% *}" == v2.11.7-security.2 ]] || die 'Caddy image lacks the required v2.11.7-security.2 backport'
}

write_application_rollback_manifest() {
  # Roll back application identity while retaining the current infrastructure.
  python3 - "$1" "$2" "$3" <<'PYROLLBACK'
import json, sys
from pathlib import Path
prior, current, output = (Path(value) for value in sys.argv[1:])
rollback = json.loads(prior.read_text())
active = json.loads(current.read_text())
rollback['infrastructure_images'] = active['infrastructure_images']
rollback.setdefault('runtime_contract', {})['caddy_version'] = active['runtime_contract']['caddy_version']
output.write_text(json.dumps(rollback, indent=2, sort_keys=True) + '\n')
PYROLLBACK
}

activate_caddy_release() {
  local container expected actual version reload_config="${1:-true}"
  container="$(production_compose ps -q caddy)" || return 1
  expected="$(docker image inspect --format '{{.Id}}' "$CADDY_IMAGE")" || return 1
  actual=""
  if [[ -n "$container" ]]; then actual="$(docker inspect --format '{{.Image}}' "$container")" || return 1; fi
  if [[ -n "$container" && "$actual" == "$expected" ]]; then
    if [[ "$reload_config" == true ]]; then
      production_compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile || return 1
    fi
  else
    # Compose recreates an existing proxy when the pinned image changes.
    production_compose up -d --no-deps caddy || return 1
  fi
  container="$(production_compose ps -q caddy)" || return 1
  [[ -n "$container" ]] || return 1
  actual="$(docker inspect --format '{{.Image}}' "$container")" || return 1
  [[ "$actual" == "$expected" ]] || { echo 'Caddy runs another image than the release manifest' >&2; return 1; }
  version="$(production_compose exec -T caddy caddy version)" || return 1
  [[ "${version%% *}" == v2.11.7-security.2 ]] || { echo 'Running Caddy lacks the required security backport' >&2; return 1; }
}

dotenv_value() {
  local env_file="$1"
  local wanted_key="$2"
  python3 - "$env_file" "$wanted_key" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
key = sys.argv[2]
try:
    lines = path.read_text(encoding="utf-8").splitlines()
except OSError:
    raise SystemExit(1)

for raw in lines:
    line = raw.strip()
    if not line or line.startswith("#"):
        continue
    if line.startswith("export "):
        line = line[7:].lstrip()
    if "=" not in line:
        continue
    candidate, value = line.split("=", 1)
    if candidate.strip() != key:
        continue
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1]
    print(value)
    raise SystemExit(0)
raise SystemExit(1)
PY
}

validate_caddy_site_address() {
  local value="$1"
  [[ "$value" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]$ ]] \
    || die "CADDY_SITE_ADDRESS must be a DNS hostname"
  [[ ! "$value" =~ ^[0-9.]+$ ]] \
    || die "CADDY_SITE_ADDRESS must be a hostname, not a numeric address"
  [[ "$value" != *..* && "$value" != localhost && "$value" != *.localhost ]] \
    || die "CADDY_SITE_ADDRESS cannot be localhost or contain empty DNS labels"
  [[ "$value" != *:* && "$value" != */* && "$value" != *\?* ]] \
    || die "CADDY_SITE_ADDRESS must not include a port, path or query"
}

validate_acme_email() {
  [[ "$1" =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]] \
    || die "ACME_EMAIL must be a valid notification email"
}

load_caddy_settings() {
  local env_file="$1"
  CADDY_SITE_ADDRESS="$(dotenv_value "$env_file" CADDY_SITE_ADDRESS 2>/dev/null || true)"
  ACME_EMAIL="$(dotenv_value "$env_file" ACME_EMAIL 2>/dev/null || true)"
  [[ -n "$CADDY_SITE_ADDRESS" ]] || die "required deployment environment value is missing: CADDY_SITE_ADDRESS"
  [[ -n "$ACME_EMAIL" ]] || die "required deployment environment value is missing: ACME_EMAIL"
  validate_caddy_site_address "$CADDY_SITE_ADDRESS"
  validate_acme_email "$ACME_EMAIL"
  export CADDY_SITE_ADDRESS ACME_EMAIL
}

require_env_value() {
  local env_file="$1"
  local key="$2"
  local value
  value="$(dotenv_value "$env_file" "$key" 2>/dev/null || true)"
  [[ -n "$value" ]] || die "required deployment environment value is missing: $key"
}

production_compose() {
  [[ -n "${EKC_ENV_FILE:-}" ]] || die "EKC_ENV_FILE is not set"
  if local_rehearsal; then
    if [[ -n "${EKC_LOCAL_OVERRIDE:-}" ]]; then
      [[ "$EKC_LOCAL_OVERRIDE" == "$EKC_LOCAL_STATE/"* ]] || die "local override must be inside isolated state"
      docker compose -p "$EKC_LOCAL_PROJECT" --env-file "$EKC_ENV_FILE" -f "$REPO_ROOT/infra/compose/local-release-rehearsal.yml" -f "$EKC_LOCAL_OVERRIDE" "$@"
      return
    fi
    docker compose -p "$EKC_LOCAL_PROJECT" --env-file "$EKC_ENV_FILE" -f "$REPO_ROOT/infra/compose/local-release-rehearsal.yml" "$@"
  else
    docker compose --env-file "$EKC_ENV_FILE" -f "$PRODUCTION_COMPOSE" "$@"
  fi
}

production_db_query() {
  production_compose exec -T postgres sh -ec \
    'exec psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "$1"' sh "$1"
}

production_db_revision() {
  local revision
  revision="$(production_db_query 'SELECT version_num FROM public.alembic_version')" || return 1
  # Do not collapse whitespace or silently use the first of multiple heads.
  [[ "$revision" =~ ^[0-9A-Za-z._-]{4,128}$ ]] || die "expected one database Alembic revision"
  printf '%s\n' "$revision"
}

verify_release_revision() {
  local head
  head="$(docker run --rm -i --network none --security-opt no-new-privileges:true --cap-drop ALL \
    --entrypoint python "$EKC_BACKEND_IMAGE" - < "$SCRIPT_DIR/release_revision.py")" || return 1
  [[ "$head" == "$RELEASE_ALEMBIC_REVISION" ]] || die "backend Alembic head differs from release manifest"
}

production_uploads_volume() {
  if local_rehearsal; then
    local isolated_volume
    isolated_volume="$(docker volume ls --quiet \
      --filter label=com.docker.compose.project="$EKC_LOCAL_PROJECT" \
      --filter label=com.docker.compose.volume=uploads | head -n 1)"
    [[ -n "$isolated_volume" ]] || die "cannot locate isolated rehearsal uploads volume"
    printf '%s\n' "$isolated_volume"
    return
  fi
  if [[ -n "${EKC_UPLOADS_VOLUME:-}" ]]; then
    printf '%s\n' "$EKC_UPLOADS_VOLUME"
    return
  fi
  local volume
  volume="$(docker volume ls --quiet \
    --filter label=com.docker.compose.project=ekc-production \
    --filter label=com.docker.compose.volume=uploads | head -n 1)"
  [[ -n "$volume" ]] || die "cannot locate production uploads volume; set EKC_UPLOADS_VOLUME explicitly"
  printf '%s\n' "$volume"
}

render_caddy_config() {
  local backend_service="$1"
  local frontend_service="$2"
  local output="$3"
  if local_rehearsal; then CADDY_TEMPLATE="$REPO_ROOT/infra/caddy/Caddyfile.local-rehearsal"; fi
  [[ -f "$CADDY_TEMPLATE" ]] || die "Caddy template does not exist: $CADDY_TEMPLATE"
  [[ "$backend_service" =~ ^backend-(blue|green)$ ]] || die "invalid backend service"
  [[ "$frontend_service" =~ ^frontend-(blue|green)$ ]] || die "invalid frontend service"
  sed \
    -e "s/__BACKEND_UPSTREAM__/$backend_service/g" \
    -e "s/__FRONTEND_UPSTREAM__/$frontend_service/g" \
    "$CADDY_TEMPLATE" > "$output"
  ! grep -q '__[A-Z_][A-Z_]*__' "$output" || die "unresolved Caddy template placeholder"
}

verify_running_release_image() {
  local service="$1" container expected actual
  container="$(production_compose ps -q "$service")"
  [[ -n "$container" ]] || die "$service is not running"
  expected="$(docker image inspect --format '{{.Id}}' "$EKC_BACKEND_IMAGE")"
  actual="$(docker inspect --format '{{.Image}}' "$container")"
  [[ "$actual" == "$expected" ]] || die "$service runs another image than the release manifest"
  production_compose exec -T "$service" python -c \
    "import os; assert os.getuid()==10001 and os.getgid()==10001; assert os.environ['RELEASE_IMAGE_DIGEST']=='$RELEASE_IMAGE_DIGEST'; assert os.environ.get('RELEASE_SOURCE_TREE_SHA256','')=='$RELEASE_SOURCE_TREE_SHA256'; s=open('/proc/self/status').read(); assert 'NoNewPrivs:\\t1' in s; assert 'CapEff:\\t0000000000000000' in s" || die "$service runtime identity/permissions differ from the release contract"
}

initialize_uploads_mount() {
  local mount="$1"
  # 一次性改变已有文件的owner；fd/O_NOFOLLOW避免同时替换路径绕出目标卷。
  docker run --rm -i --user 0:0 --cap-drop ALL --cap-add CHOWN --cap-add FOWNER \
    --cap-add DAC_OVERRIDE --security-opt no-new-privileges:true --entrypoint python \
    -v "$mount:/data/uploads" "$EKC_BACKEND_IMAGE" - <<'PYOWN'
import os,stat
root='/data/uploads'
for directory, subdirs, files, fd in os.fwalk(root, follow_symlinks=False):
    os.fchown(fd,10001,10001)
    os.fchmod(fd,0o750)
    for name in files:
        if stat.S_ISLNK(os.stat(name,dir_fd=fd,follow_symlinks=False).st_mode):
            raise RuntimeError('upload volume contains a symlink')
        child=os.open(name,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=fd)
        try:
            if not stat.S_ISREG(os.fstat(child).st_mode):
                raise RuntimeError('upload volume contains a special file')
            os.fchown(child,10001,10001)
            os.fchmod(child,0o640)
        finally:
            os.close(child)
PYOWN
}

initialize_uploads_permissions() {
  # Creates a new named volume from the image-owned directory without migrations.
  production_compose run --rm --no-deps --entrypoint python migrate -c 'pass' >/dev/null
  local volume
  if local_rehearsal; then
    volume="$(docker volume ls --quiet --filter label=com.docker.compose.project="$EKC_LOCAL_PROJECT" --filter label=com.docker.compose.volume=uploads | head -n 1)"
  else volume="$(production_uploads_volume)"; fi
  [[ -n "$volume" ]] || die 'uploads volume was not created'
  initialize_uploads_mount "$volume"
}

wait_for_backend_ready() {
  local service="$1"
  [[ "$service" =~ ^backend-(blue|green)$ ]] || die "invalid backend service"
  local container
  container="$(production_compose ps -q "$service")"
  [[ -n "$container" ]] || die "$service container was not created"
  verify_running_release_image "$service"
  for attempt in $(seq 1 45); do
    local health
    health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$container")"
    if [[ "$health" == healthy || "$health" == running ]]; then
      production_compose exec -T "$service" python -c \
        "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/ready', timeout=3).read()" >/dev/null && return
    fi
    [[ "$attempt" -lt 45 ]] || die "$service did not become ready"
    sleep 2
  done
}

smoke_frontend_backend() {
  local frontend_service="$1"
  local backend_service="$2"
  [[ "$frontend_service" =~ ^frontend-(blue|green)$ ]] || die "invalid frontend service"
  [[ "$backend_service" =~ ^backend-(blue|green)$ ]] || die "invalid backend service"
  local container expected actual
  container="$(production_compose ps -q "$frontend_service")"
  expected="$(docker image inspect --format '{{.Id}}' "$EKC_FRONTEND_IMAGE")"
  actual="$(docker inspect --format '{{.Image}}' "$container")"
  [[ "$actual" == "$expected" ]] || die 'frontend runs another image than the release manifest'
  production_compose exec -T "$frontend_service" node -e \
    "const s=require('fs').readFileSync('/proc/self/status','utf8');if(process.getuid()!==10001||process.getgid()!==10001||!/^NoNewPrivs:\\s+1$/m.test(s)||!/^CapEff:\\s+0000000000000000$/m.test(s))process.exit(1);Promise.all([fetch('http://127.0.0.1:3000'), fetch('http://$backend_service:8000/ready')]).then(async rs => { if (rs.some(r => !r.ok)) process.exit(1); }).catch(() => process.exit(1));"
}

smoke_public_https() {
  local site_address="$1"
  if local_rehearsal; then
    production_compose exec -T caddy cat /data/caddy/pki/authorities/local/root.crt | \
      production_compose exec -T frontend-blue node -e "require('https').get({hostname:'caddy',servername:'rehearsal.local',path:'/ready',ca:require('fs').readFileSync(0)},r=>{r.resume();if(r.statusCode!==200)process.exitCode=1}).on('error',e=>{console.error(e.message);process.exitCode=1})" >/dev/null
    return
  fi
  require_command curl
  for attempt in $(seq 1 30); do
    local redirect_headers
    redirect_headers="$(curl --silent --show-error --max-time 10 \
      --resolve "$site_address:80:127.0.0.1" \
      -D - -o /dev/null "http://$site_address/ready" 2>/dev/null || true)"
    if grep -Eiq '^location:[[:space:]]*https://' <<<"$redirect_headers" \
      && curl --fail --silent --show-error --location --max-time 10 \
        --resolve "$site_address:443:127.0.0.1" \
        "https://$site_address/ready" >/dev/null; then
      return
    fi
    [[ "$attempt" -lt 30 ]] || die "public HTTPS smoke failed for $site_address"
    sleep 2
  done
}

# 旧消费者退出后再清除旧心跳；随后只接受新进程写入的队列健康记录。
stop_evaluation_worker() {
  local color="$1"
  [[ "$color" =~ ^(blue|green)$ ]] || die "invalid evaluation worker color"
  if [[ -n "$(production_compose ps -q "evaluation-worker-$color")" ]]; then
    production_compose stop --timeout 3675 "evaluation-worker-$color" || return
  fi
}

start_evaluation_worker() {
  local color="$1"
  [[ "$color" =~ ^(blue|green)$ ]] || die "invalid evaluation worker color"
  production_compose run --rm --no-deps --entrypoint python "evaluation-worker-$color" -c \
    "import asyncio; from redis.asyncio import Redis; from app.config import settings; asyncio.run(Redis.from_url(settings.redis_url).delete('evaluation:health-check'))" >/dev/null || return

  production_compose --profile "$color" up -d "evaluation-worker-$color" || return
  local container health
  container="$(production_compose ps -q "evaluation-worker-$color")"
  [[ -n "$container" ]] || return 1
  local health_attempts=45
  if local_rehearsal; then health_attempts=5; fi
  for attempt in $(seq 1 "$health_attempts"); do
    health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}' "$container")"
    if [[ "$health" == healthy ]]; then verify_running_release_image "evaluation-worker-$color"; return; fi
    sleep 2
  done
  return 1
}

# 新消费者未就绪时恢复同一旧版本的代理和两类worker；停止失败时调用方必须先拒绝恢复。
restore_active_color() {
  local old="$1" target="$2" state="$3" restored
  production_compose stop "worker-$target" || return
  restored="$(mktemp "$state/.Caddyfile.recovery.XXXXXX")" || return
  render_caddy_config "backend-$old" "frontend-$old" "$restored" || return
  mv "$restored" "$state/Caddyfile" || return
  production_compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile || return
  production_compose start "worker-$old" "evaluation-worker-$old" || return
  # 状态提交或evidence写入失败同样要恢复持久游标，避免代理/消费者与文件分离。
  if [[ -f "$state/current-release.before.json" ]]; then
    cp "$state/current-release.before.json" "$state/current-release.json" || return
  fi
  printf '%s\n' "$old" > "$state/active-color"
}
