"""Write a checksum-bearing backup manifest without including credential values."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--dump", required=True)
    parser.add_argument("--uploads-archive", required=True)
    parser.add_argument("--uploads-files", required=True)
    parser.add_argument("--release-manifest", required=True)
    parser.add_argument("--documents", type=int, required=True)
    parser.add_argument("--users", type=int, required=True)
    parser.add_argument("--workspaces", type=int, required=True)
    parser.add_argument("--workspace-members", type=int, required=True)
    parser.add_argument("--knowledge-bases", type=int, required=True)
    parser.add_argument("--permissions", type=int, required=True)
    parser.add_argument("--chunks", type=int, required=True)
    parser.add_argument("--messages", type=int, required=True)
    parser.add_argument("--citations", type=int, required=True)
    parser.add_argument("--audit-logs", type=int, required=True)
    parser.add_argument("--model-cost-entries", type=int, required=True)
    args = parser.parse_args()

    dump = Path(args.dump)
    uploads_archive = Path(args.uploads_archive)
    uploads_files = Path(args.uploads_files)
    release_manifest = Path(args.release_manifest)
    upload_payload = json.loads(uploads_files.read_text(encoding="utf-8"))
    if not isinstance(upload_payload.get("files"), list):
        raise SystemExit("uploads file manifest is invalid")

    payload = {
        "schema_version": 1,
        "completed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "database": {
            "format": "pg_dump -Fc",
            "file": dump.name,
            "sha256": sha256_file(dump),
            "counts": {
                "users": max(0, args.users),
                "workspaces": max(0, args.workspaces),
                "workspace_members": max(0, args.workspace_members),
                "knowledge_bases": max(0, args.knowledge_bases),
                "permissions": max(0, args.permissions),
                "documents": max(0, args.documents),
                "chunks": max(0, args.chunks),
                "messages": max(0, args.messages),
                "citations": max(0, args.citations),
                "audit_logs": max(0, args.audit_logs),
                "model_cost_entries": max(0, args.model_cost_entries),
            },
        },
        "uploads": {
            "archive": uploads_archive.name,
            "archive_sha256": sha256_file(uploads_archive),
            "files_manifest": uploads_files.name,
            "files_manifest_sha256": sha256_file(uploads_files),
            "files": upload_payload["files"],
        },
        "release_manifest": {
            "file": release_manifest.name,
            "sha256": sha256_file(release_manifest),
        },
    }
    Path(args.output).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
