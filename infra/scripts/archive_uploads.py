"""Create a deterministic upload archive and a per-file checksum manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tarfile
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--archive", required=True)
    parser.add_argument("--manifest", required=True)
    args = parser.parse_args()

    source = Path(args.source).resolve()
    archive = Path(args.archive)
    manifest = Path(args.manifest)
    if not source.is_dir():
        raise SystemExit(f"upload source is not a directory: {source}")
    if args.archive != "-":
        archive.parent.mkdir(parents=True, exist_ok=True)
    files: list[dict[str, int | str]] = []

    tar_handle = tarfile.open(fileobj=sys.stdout.buffer, mode="w|") if args.archive == "-" else tarfile.open(archive, "w")
    with tar_handle as tar:
        for path in sorted((item for item in source.rglob("*") if item.is_file()), key=lambda item: str(item)):
            relative = path.relative_to(source)
            tar.add(path, arcname=str(relative), recursive=False)
            files.append(
                {
                    "path": str(relative),
                    "sha256": sha256_file(path),
                    "size": path.stat().st_size,
                }
            )

    payload = json.dumps({"schema_version": 1, "files": files}, ensure_ascii=False, sort_keys=True) + "\n"
    if args.manifest == "-":
        sys.stderr.write(payload)
    else:
        manifest.write_text(payload, encoding="utf-8")


if __name__ == "__main__":
    main()
