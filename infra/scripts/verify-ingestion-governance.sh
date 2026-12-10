#!/usr/bin/env bash
# Run destructive ingestion governance checks in an isolated local Compose project.
set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)"

usage() {
  cat <<'USAGE'
Usage: verify-ingestion-governance.sh [--keep] [--evidence-dir DIR]

Optional:
  CLAMAV_IMAGE  Must match infra/security/infrastructure-images.json when set.

The script creates only a uniquely named Compose project and disposable
PostgreSQL databases whose names contain "verify". It uses deterministic local
Providers and writes sanitized JSON evidence under output/acceptance by default.
USAGE
}

keep=false
evidence_dir=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --keep) keep=true; shift ;;
    --evidence-dir) evidence_dir="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'ERROR: unknown argument: %s\n' "$1" >&2; usage >&2; exit 1 ;;
  esac
done

command -v docker >/dev/null || {
  printf 'ERROR: docker is required\n' >&2
  exit 1
}
docker info >/dev/null 2>&1 || {
  printf 'ERROR: Docker daemon is not available\n' >&2
  exit 1
}

locked_clamav_image="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["clamav"])' "$REPO_ROOT/infra/security/infrastructure-images.json")"
clamav_image="${CLAMAV_IMAGE:-$locked_clamav_image}"
[[ "$clamav_image" == "$locked_clamav_image" ]] || {
  printf 'ERROR: CLAMAV_IMAGE differs from the validated infrastructure lock\n' >&2
  exit 1
}
[[ "$clamav_image" =~ @sha256:[0-9a-fA-F]{64}$ ]] || {
  printf 'ERROR: CLAMAV_IMAGE must be pinned by sha256 digest\n' >&2
  exit 1
}

run_id="$(date -u +%Y%m%dT%H%M%SZ)-$$"
project_name="rag-ingestion-verify-$(printf '%s' "$run_id" | tr '[:upper:]' '[:lower:]')"
if [[ -z "$evidence_dir" ]]; then
  evidence_dir="$REPO_ROOT/output/acceptance/ingestion-governance/$run_id"
elif [[ "$evidence_dir" != /* ]]; then
  evidence_dir="$REPO_ROOT/$evidence_dir"
fi
mkdir -p "$evidence_dir"

compose=(
  docker compose
  --project-name "$project_name"
  -f "$REPO_ROOT/docker-compose.yml"
  -f "$REPO_ROOT/infra/compose/ingestion-verification.yml"
)

cleanup() {
  if [[ "$keep" != true ]]; then
    "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

export POSTGRES_USER=postgres
export POSTGRES_PASSWORD=postgres
export POSTGRES_DB=ekc_verify
export CLAMAV_VERIFY_PORT="${CLAMAV_VERIFY_PORT:-3310}"
export TEST_POSTGRES_DATABASE_URL="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/ekc_verify"
export CLAMAV_HOST=127.0.0.1
export CLAMAV_PORT="$CLAMAV_VERIFY_PORT"
export LLM_PROVIDER=dev
export EMBEDDING_PROVIDER=dev
export RERANK_PROVIDER=dev
export VISION_PROVIDER=dev
export OCR_PROVIDER=dev

"${compose[@]}" up -d postgres redis clamav

deadline=$((SECONDS + 180))
until [[ "$(docker inspect --format '{{.State.Health.Status}}' "$("${compose[@]}" ps -q clamav)" 2>/dev/null || true)" == "healthy" ]]; do
  if (( SECONDS >= deadline )); then
    "${compose[@]}" logs --no-color clamav >"$evidence_dir/clamav-startup.log" 2>&1 || true
    printf 'ERROR: ClamAV did not become healthy\n' >&2
    exit 1
  fi
  sleep 3
done

(
  cd "$REPO_ROOT/backend"
  PYTHONPATH=. uv run python scripts/verify_ingestion_governance.py \
    all --output "$evidence_dir/governance.json"
  PYTHONPATH=. uv run python benchmarks/ingestion/run_benchmark.py \
    --enforce-gates --output "$evidence_dir/benchmark.json"
  PYTHONPATH=. uv run alembic heads >"$evidence_dir/alembic-heads.txt"
)

docker image inspect "$clamav_image" \
  --format '{{json .RepoDigests}}' >"$evidence_dir/clamav-image-digests.json"
printf '%s\n' "$run_id" >"$evidence_dir/run-id.txt"
printf 'Ingestion governance verification passed. Evidence: %s\n' "$evidence_dir"
