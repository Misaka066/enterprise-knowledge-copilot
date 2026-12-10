#!/usr/bin/env bash
# Restore the latest (or selected) encrypted backup into an isolated Compose project.
set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

RESTORE_COMPOSE="$REPO_ROOT/infra/compose/restore-drill.yml"

usage() {
  cat <<'USAGE'
Usage: restore-drill.sh --env-file FILE [--snapshot SNAPSHOT] [--project-name NAME]
USAGE
}

env_file=""
snapshot="latest"
project_name="ekc-restore-$(date +%s)"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file) env_file="$2"; shift 2 ;;
    --snapshot) snapshot="$2"; shift 2 ;;
    --project-name) project_name="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[[ -n "$env_file" ]] || { usage >&2; die "env file is required"; }
[[ -f "$env_file" ]] || die "deployment environment file does not exist: $env_file"
[[ "$project_name" =~ ^ekc-restore-[A-Za-z0-9_-]+$ ]] || die "restore project name must start with ekc-restore-"
for command in docker python3 restic; do
  require_command "$command"
done
for key in POSTGRES_PASSWORD JWT_SECRET PROVIDER_CREDENTIALS_ENCRYPTION_KEY AGENT_EXECUTION_ENCRYPTION_KEY RESTIC_REPOSITORY RESTIC_PASSWORD_FILE; do
  require_env_value "$env_file" "$key"
done
export RESTIC_REPOSITORY="$(dotenv_value "$env_file" RESTIC_REPOSITORY)"
export RESTIC_PASSWORD_FILE="$(dotenv_value "$env_file" RESTIC_PASSWORD_FILE)"
[[ -r "$RESTIC_PASSWORD_FILE" ]] || die "RESTIC_PASSWORD_FILE is not readable by this host"

work_dir="$(mktemp -d "${TMPDIR:-/tmp}/ekc-restore.XXXXXX")"
restore_started_epoch="$(date +%s)"
started=false
restore_compose() {
  docker compose --project-name "$project_name" --env-file "$env_file" -f "$RESTORE_COMPOSE" "$@"
}
cleanup() {
  if [[ "$started" == true ]]; then
    restore_compose down --volumes --remove-orphans >/dev/null 2>&1 || true
  fi
  rm -rf -- "$work_dir"
}
trap cleanup EXIT

restic restore "$snapshot" --target "$work_dir/raw"
find_artifact() {
  local name="$1"
  local found
  found="$(find "$work_dir/raw" -type f -name "$name" -print -quit)"
  [[ -n "$found" ]] || die "restored snapshot is missing $name"
  printf '%s\n' "$found"
}

dump_path="$(find_artifact ekc.dump)"
uploads_archive="$(find_artifact uploads.tar)"
uploads_files="$(find_artifact uploads-files.json)"
backup_manifest="$(find_artifact backup-manifest.json)"
release_manifest="$(find_artifact release-manifest.json)"
staging="$work_dir/staging"
mkdir -p "$staging/uploads"
cp -- "$dump_path" "$staging/ekc.dump"
cp -- "$uploads_archive" "$staging/uploads.tar"
cp -- "$uploads_files" "$staging/uploads-files.json"
cp -- "$backup_manifest" "$staging/backup-manifest.json"
cp -- "$release_manifest" "$staging/release-manifest.json"
python3 "$SCRIPT_DIR/verify_backup_artifacts.py" \
  --manifest "$staging/backup-manifest.json" \
  --dump "$staging/ekc.dump" \
  --uploads-archive "$staging/uploads.tar" \
  --uploads-files "$staging/uploads-files.json" \
  --release-manifest "$staging/release-manifest.json" \
  --extract-to "$staging/uploads"

load_release_manifest "$staging/release-manifest.json"
EKC_ENV_FILE="$env_file"
RESTORE_DUMP_PATH="$staging/ekc.dump"
RESTORE_UPLOADS_DIR="$staging/uploads"
RESTORE_MANIFEST_PATH="$staging/backup-manifest.json"
export EKC_ENV_FILE RESTORE_DUMP_PATH RESTORE_UPLOADS_DIR RESTORE_MANIFEST_PATH

postgres_user="$(dotenv_value "$env_file" POSTGRES_USER 2>/dev/null || printf postgres)"
postgres_db="$(dotenv_value "$env_file" POSTGRES_DB 2>/dev/null || printf ekc)"
# mktemp is private to the host; only copied recovery artifacts become container-readable.
# Parent execute permissions expose no other file; upload ownership is initialized once.
chmod 0711 "$work_dir" "$staging"
chmod 0644 "$staging/ekc.dump" "$staging/backup-manifest.json"
initialize_uploads_mount "$staging/uploads"
restore_compose config --quiet
restore_compose up -d postgres redis
started=true
for attempt in $(seq 1 45); do
  if restore_compose exec -T postgres pg_isready -U "$postgres_user" -d "$postgres_db" >/dev/null 2>&1; then
    break
  fi
  [[ "$attempt" -lt 45 ]] || die "isolated PostgreSQL did not become ready"
  sleep 2
done
restore_compose exec -T postgres sh -ec \
  'pg_restore --exit-on-error --clean --if-exists --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB" /backup/ekc.dump'
restore_compose up -d backend
for attempt in $(seq 1 45); do
  if restore_compose exec -T backend python -c \
    "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/ready', timeout=3).read()" >/dev/null 2>&1; then
    break
  fi
  [[ "$attempt" -lt 45 ]] || die "restored backend did not become ready"
  sleep 2
done
current_revision="$(restore_compose exec -T backend python -m alembic current 2>/dev/null | awk 'NR == 1 {print $1}')"
[[ "$current_revision" == "$RELEASE_ALEMBIC_REVISION" ]] \
  || die "restored Alembic revision $current_revision does not match backup release $RELEASE_ALEMBIC_REVISION"
restore_compose exec -T backend python -m scripts.verify_restore \
  --manifest /restore/backup-manifest.json --uploads-dir /data/uploads

uploads_volume="$(production_uploads_volume)"
python3 - "$staging/restore-drill-success.json" "$restore_started_epoch" <<'PY'
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

started_at = datetime.fromtimestamp(float(sys.argv[2]), tz=timezone.utc)
completed_at = datetime.now(timezone.utc)
Path(sys.argv[1]).write_text(
    json.dumps(
        {
            "started_at": started_at.isoformat().replace("+00:00", "Z"),
            "completed_at": completed_at.isoformat().replace("+00:00", "Z"),
            "duration_seconds": max(0.0, (completed_at - started_at).total_seconds()),
        }
    )
    + "\n",
    encoding="utf-8",
)
PY
cat "$staging/restore-drill-success.json" | docker run --rm -i --user 10001:10001 \
  --security-opt no-new-privileges:true --cap-drop ALL --entrypoint /bin/sh \
  -v "$uploads_volume:/data/uploads" \
  "$EKC_BACKEND_IMAGE" -ec \
  'umask 027; mkdir -p /data/uploads/.operations; cat > /data/uploads/.operations/restore-drill-success.json'

printf 'Isolated restore drill completed for backup release %s.\n' "$RELEASE_GIT_SHA"
