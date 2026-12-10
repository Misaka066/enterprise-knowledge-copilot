"""Validate an isolated restored database and uploads volume without calling a Provider."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from sqlalchemy import text

from app.db import engine
from app.services.agent_run_service import open_execution_payload_for_reconciliation
from app.services.provider_connection_service import ProviderCredentialVault


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _uploads_inventory(root: Path) -> list[dict[str, int | str]]:
    files: list[dict[str, int | str]] = []
    for path in sorted((item for item in root.rglob("*") if item.is_file()), key=lambda item: str(item)):
        files.append(
            {
                "path": str(path.relative_to(root)),
                "sha256": _sha256_file(path),
                "size": path.stat().st_size,
            }
        )
    return files


async def _database_counts() -> dict[str, int]:
    tables = (
        "users",
        "workspaces",
        "workspace_members",
        "knowledge_bases",
        "permissions",
        "documents",
        "chunks",
        "messages",
        "citations",
        "audit_logs",
        "model_cost_entries",
    )
    async with engine.connect() as connection:
        counts = {
            table: int((await connection.scalar(text(f"SELECT count(*) FROM {table}"))) or 0)
            for table in tables
        }
        orphaned_citations = int(
            (await connection.scalar(
                text(
                    "SELECT count(*) FROM citations c "
                    "LEFT JOIN chunks ch ON ch.id = c.chunk_id "
                    "WHERE c.chunk_id IS NOT NULL AND ch.id IS NULL"
                )
            ))
            or 0
        )
        owner_mismatches = int(
            (await connection.scalar(
                text(
                    "SELECT count(*) FROM workspaces w "
                    "LEFT JOIN workspace_members wm ON wm.workspace_id = w.id "
                    "AND wm.user_id = w.owner_id AND wm.role = 'owner' "
                    "WHERE wm.user_id IS NULL"
                )
            ))
            or 0
        )
    if orphaned_citations:
        raise RuntimeError(f"restored citation references are unresolved: {orphaned_citations}")
    if owner_mismatches:
        raise RuntimeError(f"restored workspace ownership is inconsistent: {owner_mismatches}")
    return counts


async def _verify_ciphertexts() -> dict[str, int]:
    vault = ProviderCredentialVault()
    provider_checked = 0
    agent_payload_checked = 0
    from app.db import SessionLocal

    async with SessionLocal() as session:
        provider_payloads = list(
            await session.scalars(
                text(
                    "SELECT credential_ciphertext FROM provider_connections "
                    "WHERE credential_ciphertext IS NOT NULL"
                )
            )
        )
        for payload in provider_payloads:
            vault.open(str(payload))
            provider_checked += 1

        agent_payloads = list(
            await session.scalars(
                text(
                    "SELECT execution_payload FROM agent_steps "
                    "WHERE execution_payload IS NOT NULL"
                )
            )
        )
        for payload in agent_payloads:
            if open_execution_payload_for_reconciliation(str(payload)) is None:
                raise RuntimeError("restored agent execution payload cannot be decrypted")
            agent_payload_checked += 1
    return {"provider_credentials": provider_checked, "agent_execution_payloads": agent_payload_checked}


async def _run(manifest_path: Path, uploads_dir: Path) -> dict[str, object]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_counts = manifest["database"]["counts"]
    counts = await _database_counts()
    if counts != {key: int(expected_counts[key]) for key in counts}:
        raise RuntimeError(f"database counts differ from backup manifest: expected={expected_counts} actual={counts}")
    uploads = _uploads_inventory(uploads_dir)
    if uploads != manifest["uploads"]["files"]:
        raise RuntimeError("restored upload files differ from backup manifest")
    ciphertexts = await _verify_ciphertexts()
    return {
        "status": "verified",
        "database_counts": counts,
        "citation_references_resolved": counts["citations"],
        "upload_files": len(uploads),
        "ciphertexts": ciphertexts,
    }


async def _run_with_cleanup(
    manifest_path: Path,
    uploads_dir: Path,
) -> dict[str, object]:
    try:
        return await _run(manifest_path, uploads_dir)
    finally:
        # asyncpg connections and the engine must be closed on the same event
        # loop that created them; a second asyncio.run() emits cross-loop errors.
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", default="/restore/backup-manifest.json")
    parser.add_argument("--uploads-dir", default="/data/uploads")
    args = parser.parse_args()
    report = asyncio.run(
        _run_with_cleanup(Path(args.manifest), Path(args.uploads_dir))
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
