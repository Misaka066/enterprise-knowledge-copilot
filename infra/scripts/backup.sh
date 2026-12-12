#!/usr/bin/env bash
# Back up PostgreSQL, uploads and a checksum manifest into an encrypted restic repository.
set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

usage() {
  cat <<'USAGE'
Usage: backup.sh --env-file FILE --manifest FILE [--infrastructure-manifest FILE] [--check]
USAGE
}

env_file=""
release_manifest=""
infrastructure_manifest=""
check_only=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file) env_file="$2"; shift 2 ;;
    --manifest) release_manifest="$2"; shift 2 ;;
    --infrastructure-manifest) infrastructure_manifest="$2"; shift 2 ;;
    --check) check_only=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[[ -n "$env_file" ]] || { usage >&2; die "env file is required"; }
[[ -f "$env_file" ]] || die "deployment environment file does not exist: $env_file"
for command in docker python3 restic; do
  require_command "$command"
done
for key in RESTIC_REPOSITORY RESTIC_PASSWORD_FILE; do
  require_env_value "$env_file" "$key"
done
export RESTIC_REPOSITORY="$(dotenv_value "$env_file" RESTIC_REPOSITORY)"
export RESTIC_PASSWORD_FILE="$(dotenv_value "$env_file" RESTIC_PASSWORD_FILE)"
[[ -r "$RESTIC_PASSWORD_FILE" ]] || die "RESTIC_PASSWORD_FILE is not readable by this host"

if [[ "$check_only" == true ]]; then
  restic check
  printf 'restic check completed successfully.\n'
  exit 0
fi

[[ -n "$release_manifest" ]] || { usage >&2; die "release manifest is required for a backup"; }
EKC_ENV_FILE="$env_file"
export EKC_ENV_FILE

state_dir="${EKC_STATE_DIR:-$REPO_ROOT/.runtime/production}"
if [[ "${release_manifest##*/}" == current-release.json ]]; then
  state_dir="$(dirname -- "$release_manifest")"
fi
if local_rehearsal; then state_dir="$EKC_LOCAL_STATE"; fi
mkdir -p "$state_dir"
lock_dir="$state_dir/.backup.lock"
if ! mkdir "$lock_dir" 2>/dev/null; then
  die "another backup or restore operation is already in progress"
fi
work_dir="$(mktemp -d "${TMPDIR:-/tmp}/ekc-backup.XXXXXX")"
cleanup() {
  rm -rf -- "$work_dir"
  rmdir "$lock_dir" 2>/dev/null || true
}
trap cleanup EXIT

# Freeze the exact manifest we validate, not a path that can change during pg_dump.
# During deploy only the infrastructure pins come from the incoming release.
stage_release() {
  if [[ -n "$infrastructure_manifest" ]]; then
    write_application_rollback_manifest "$1" "$infrastructure_manifest" "$work_dir/release-manifest.json"
  else
    cp "$1" "$work_dir/release-manifest.json"
  fi
  load_release_manifest "$work_dir/release-manifest.json"
}

stage_release "$release_manifest"
db_revision="$(production_db_revision)"
# Application rollback leaves additive migrations in place. Use only a recorded,
# successfully migrated image in this case; never relabel the old image.
if [[ "$db_revision" != "$RELEASE_ALEMBIC_REVISION" && "${release_manifest##*/}" == current-release.json \
    && -f "$state_dir/database-release.json" ]]; then
  stage_release "$state_dir/database-release.json"
fi
[[ "$db_revision" == "$RELEASE_ALEMBIC_REVISION" ]] \
  || die "database revision $db_revision does not match backup release $RELEASE_ALEMBIC_REVISION"
verify_release_revision
uploads_volume="$(production_uploads_volume)"
production_compose exec -T postgres sh -ec \
  'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$work_dir/ekc.dump"
[[ "$(production_db_revision)" == "$db_revision" ]] || die "database revision changed during backup"

docker run --rm --user 10001:10001 --security-opt no-new-privileges:true --cap-drop ALL --entrypoint python \
  -v "$uploads_volume:/source:ro" \
  -v "$SCRIPT_DIR/archive_uploads.py:/archive_uploads.py:ro" \
  "$EKC_BACKEND_IMAGE" /archive_uploads.py \
  --source /source --archive - --manifest - > "$work_dir/uploads.tar" 2> "$work_dir/uploads-files.json"

query_count() {
  local table="$1"
  production_compose exec -T postgres sh -ec \
    'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SELECT count(*) FROM $1"' \
    sh "$table" | tr -d '[:space:]'
}

documents="$(query_count documents)"
users="$(query_count users)"
workspaces="$(query_count workspaces)"
workspace_members="$(query_count workspace_members)"
knowledge_bases="$(query_count knowledge_bases)"
permissions="$(query_count permissions)"
chunks="$(query_count chunks)"
messages="$(query_count messages)"
citations="$(query_count citations)"
audit_logs="$(query_count audit_logs)"
model_cost_entries="$(query_count model_cost_entries)"
python3 "$SCRIPT_DIR/backup_manifest.py" \
  --output "$work_dir/backup-manifest.json" \
  --dump "$work_dir/ekc.dump" \
  --uploads-archive "$work_dir/uploads.tar" \
  --uploads-files "$work_dir/uploads-files.json" \
  --release-manifest "$work_dir/release-manifest.json" \
  --users "$users" --workspaces "$workspaces" --workspace-members "$workspace_members" \
  --knowledge-bases "$knowledge_bases" --permissions "$permissions" \
  --documents "$documents" --chunks "$chunks" --messages "$messages" \
  --citations "$citations" --audit-logs "$audit_logs" \
  --model-cost-entries "$model_cost_entries"

if ! restic snapshots --latest 1 >/dev/null 2>&1; then
  restic init
fi
(
  cd "$work_dir"
  restic backup --tag ekc --tag daily \
    ekc.dump uploads.tar uploads-files.json backup-manifest.json release-manifest.json
)
restic forget --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune

python3 - "$work_dir/backup-success.json" <<'PY'
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

Path(sys.argv[1]).write_text(
    json.dumps({"completed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}) + "\n",
    encoding="utf-8",
)
PY
cat "$work_dir/backup-success.json" | docker run --rm -i --user 10001:10001 \
  --security-opt no-new-privileges:true --cap-drop ALL --entrypoint /bin/sh \
  -v "$uploads_volume:/data/uploads" \
  "$EKC_BACKEND_IMAGE" -ec \
  'umask 027; mkdir -p /data/uploads/.operations; cat > /data/uploads/.operations/backup-success.json'

printf 'Backup completed; restic retention is 7 daily, 4 weekly, 6 monthly snapshots.\n'
