"""Verify a restic-restored backup and safely expand its uploads archive."""

from __future__ import annotations

import argparse
import hashlib
import json
import tarfile
from pathlib import Path, PurePosixPath


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_extract(archive: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r") as tar:
        members = tar.getmembers()
        for member in members:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or member.issym() or member.islnk():
                raise RuntimeError(f"unsafe uploads archive member: {member.name!r}")
        # The members were validated above. Extract one-by-one for Python 3.11
        # compatibility; the ``filter=`` argument is not available there.
        for member in members:
            tar.extract(member, target)


def file_inventory(root: Path) -> list[dict[str, int | str]]:
    files: list[dict[str, int | str]] = []
    for path in sorted((item for item in root.rglob("*") if item.is_file()), key=lambda item: str(item)):
        files.append(
            {
                "path": str(path.relative_to(root)),
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
            }
        )
    return files


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--dump", required=True)
    parser.add_argument("--uploads-archive", required=True)
    parser.add_argument("--uploads-files", required=True)
    parser.add_argument("--release-manifest", required=True)
    parser.add_argument("--extract-to", required=True)
    args = parser.parse_args()

    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dump = Path(args.dump)
    uploads_archive = Path(args.uploads_archive)
    uploads_files = Path(args.uploads_files)
    release_manifest = Path(args.release_manifest)

    checks = (
        (dump, manifest["database"]["sha256"]),
        (uploads_archive, manifest["uploads"]["archive_sha256"]),
        (uploads_files, manifest["uploads"]["files_manifest_sha256"]),
        (release_manifest, manifest["release_manifest"]["sha256"]),
    )
    for path, expected in checks:
        if sha256_file(path) != expected:
            raise RuntimeError(f"checksum mismatch: {path.name}")

    recorded_uploads = json.loads(uploads_files.read_text(encoding="utf-8"))
    if recorded_uploads.get("files") != manifest["uploads"]["files"]:
        raise RuntimeError("uploads file manifest does not match backup manifest")

    destination = Path(args.extract_to)
    safe_extract(uploads_archive, destination)
    if file_inventory(destination) != manifest["uploads"]["files"]:
        raise RuntimeError("restored uploads do not match the recorded file checksums")

    print(json.dumps({"status": "verified", "upload_files": len(manifest["uploads"]["files"])}))


if __name__ == "__main__":
    main()
