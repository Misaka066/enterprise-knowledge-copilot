#!/usr/bin/env bash
# Create the immutable release record consumed by single-host deployment.
set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

usage() {
  cat <<'USAGE'
Usage: write-release-manifest.sh --backend-image IMAGE --frontend-image IMAGE --caddy-image IMAGE \
  --git-sha SHA --source-tree-sha256 SHA256 --alembic-revision REVISION --config-version VERSION --output FILE \
  [--worker-image IMAGE] [--tools-image IMAGE] [--rollback-manifest FILE]
USAGE
}

backend_image=""
frontend_image=""
worker_image=""
tools_image=""
caddy_image=""
git_sha=""
source_tree_sha256=""
alembic_revision=""
config_version=""
output=""
rollback_manifest=""
infrastructure_file="$REPO_ROOT/infra/security/infrastructure-images.json"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --backend-image) backend_image="$2"; shift 2 ;;
    --frontend-image) frontend_image="$2"; shift 2 ;;
    --worker-image) worker_image="$2"; shift 2 ;;
    --tools-image) tools_image="$2"; shift 2 ;;
    --caddy-image) caddy_image="$2"; shift 2 ;;
    --source-tree-sha256) source_tree_sha256="$2"; shift 2 ;;
    --git-sha) git_sha="$2"; shift 2 ;;
    --alembic-revision) alembic_revision="$2"; shift 2 ;;
    --config-version) config_version="$2"; shift 2 ;;
    --output) output="$2"; shift 2 ;;
    --infrastructure-file) infrastructure_file="$2"; shift 2 ;;
    --rollback-manifest) rollback_manifest="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[[ -z "$tools_image" ]] || is_pinned_image "$tools_image" || die "tools image must be pinned by digest"
[[ -n "$caddy_image" ]] && is_pinned_image "$caddy_image" || die "patched Caddy image must be supplied and pinned by digest"

[[ -n "$backend_image" && -n "$frontend_image" && -n "$git_sha" && -n "$alembic_revision" && -n "$config_version" && -n "$output" ]] \
  || { usage >&2; die "all required release fields must be supplied"; }
[[ "$source_tree_sha256" =~ ^[0-9a-f]{64}$ ]] || die "source tree SHA256 is required for the actual source artifact"
worker_image="${worker_image:-$backend_image}"
for image in "$backend_image" "$frontend_image" "$worker_image"; do
  is_pinned_image "$image" || die "release images must use @sha256 digests"
done
[[ "$git_sha" =~ ^[0-9A-Za-z._-]{7,128}$ ]] || die "invalid git SHA"
[[ "$alembic_revision" =~ ^[0-9A-Za-z._-]{4,128}$ ]] || die "invalid Alembic revision"

mkdir -p "$(dirname -- "$output")"
python3 - "$output" "$backend_image" "$frontend_image" "$worker_image" "$git_sha" "$alembic_revision" "$config_version" "$rollback_manifest" "$infrastructure_file" "$source_tree_sha256" "$tools_image" "$caddy_image" <<'PY'
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

(
    output,
    backend,
    frontend,
    worker,
    git_sha,
    revision,
    config_version,
    rollback_path,
    infrastructure_path,
    source_tree_sha256,
    tools_image,
    caddy_image,
) = sys.argv[1:]

rollback = None
if rollback_path:
    try:
        previous = json.loads(Path(rollback_path).read_text(encoding="utf-8"))
        images = previous["images"]
        rollback = {
            "release_git_sha": previous["release"]["git_sha"],
            "backend": images["backend"],
            "frontend": images["frontend"],
            "worker": images.get("worker", images["backend"]),
            "evaluation_worker": images.get("evaluation_worker", images["backend"]),
        }
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"rollback manifest is invalid: {exc}")

payload = {
    "schema_version": 2,
    "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    "release": {"git_sha": git_sha, "image_digest": backend.rsplit("@", 1)[-1], "source_tree_sha256": source_tree_sha256},
    "runtime_contract": {"uid": 10001, "gid": 10001, "acceptance_purpose_revision": "20261105_0051", "caddy_version": "v2.11.7-security.2"},
    "infrastructure_images": json.loads(Path(infrastructure_path).read_text()),
    "images": {"backend": backend, "frontend": frontend, "worker": worker, "evaluation_worker": backend},
    "alembic_revision": revision,
    "config_version": config_version,
    # The first release has no predecessor. Later manifests are generated with
    # --rollback-manifest and carry fully pinned rollback images.
    "rollback": rollback,
}
payload["infrastructure_images"]["caddy"] = caddy_image
if tools_image:
    payload["images"]["tools"] = tools_image
    payload["tool_runtime_image"] = backend
Path(output).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
PY

printf 'Wrote release manifest: %s\n' "$output"
