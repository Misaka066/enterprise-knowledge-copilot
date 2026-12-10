"""Run destructive ingestion-governance checks against disposable test resources.

The verifier never reads ``DATABASE_URL``. Database scenarios require
``TEST_POSTGRES_DATABASE_URL`` whose database name contains ``test`` or
``verify``. Reports contain assertion results and timings only; captured
document or Provider payloads are never serialized.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any
from unittest.mock import AsyncMock, patch
import uuid

from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings
from app.ingestion.antivirus import (
    AntivirusUnavailable,
    MalwareDetected,
    scan_with_clamav,
)


_SAFE_DATABASE_RE = re.compile(r"^[a-zA-Z0-9_]+$")
_EICAR = (
    b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$"
    b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
)
_HEAD = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic")).get_current_head()


class VerificationError(RuntimeError):
    """A sanitized verification failure safe to include in evidence."""


def _test_database_url(value: str | None = None) -> URL:
    raw = value if value is not None else os.getenv("TEST_POSTGRES_DATABASE_URL", "")
    if not raw:
        raise VerificationError("TEST_POSTGRES_DATABASE_URL is required")
    url = make_url(raw)
    name = url.database or ""
    if (
        not _SAFE_DATABASE_RE.fullmatch(name)
        or not any(marker in name.casefold() for marker in ("test", "verify"))
    ):
        raise VerificationError(
            "verification database name must contain 'test' or 'verify'"
        )
    return url


def _database_url(base: URL, suffix: str) -> URL:
    max_base = 63 - len(suffix) - 1
    name = f"{(base.database or '')[:max_base]}_{suffix}"
    if not _SAFE_DATABASE_RE.fullmatch(name):
        raise VerificationError("derived verification database name is unsafe")
    return base.set(database=name)


def _async_driver_url(url: URL) -> str:
    return str(url.set(drivername="postgresql+asyncpg").render_as_string(False))


async def _recreate_database(base: URL, target: URL) -> None:
    admin = base.set(database="postgres", drivername="postgresql+asyncpg")
    target_name = target.database or ""
    if not any(marker in target_name.casefold() for marker in ("test", "verify")):
        raise VerificationError("refusing to recreate a non-verification database")
    engine = create_async_engine(
        admin,
        isolation_level="AUTOCOMMIT",
        pool_size=1,
        max_overflow=0,
    )
    try:
        async with engine.connect() as connection:
            await connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :database AND pid <> pg_backend_pid()"
                ),
                {"database": target_name},
            )
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{target_name}"'))
            await connection.execute(text(f'CREATE DATABASE "{target_name}"'))
    finally:
        await engine.dispose()


def _run_alembic(url: URL, *arguments: str, expect_failure: bool = False) -> None:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = _async_driver_url(url)
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=Path(__file__).resolve().parents[1],
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if expect_failure:
        if completed.returncode == 0:
            raise VerificationError("forward-only downgrade unexpectedly succeeded")
    elif completed.returncode != 0:
        raise VerificationError(f"alembic command failed: {' '.join(arguments)}")


async def _seed_0034_history(url: URL) -> dict[str, str]:
    identifiers = {
        "user_id": str(uuid.uuid4()),
        "workspace_id": str(uuid.uuid4()),
        "kb_id": str(uuid.uuid4()),
        "document_id": str(uuid.uuid4()),
        "version_id": str(uuid.uuid4()),
        "chunk_id": str(uuid.uuid4()),
    }
    embedding = "[" + ",".join("0" for _ in range(settings.embedding_dim)) + "]"
    engine = create_async_engine(_async_driver_url(url))
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO users "
                    "(id,email,hashed_password,display_name,role,is_active) "
                    "VALUES (:user_id,:email,'unused','Verifier','user',true)"
                ),
                {
                    **identifiers,
                    "email": f"verify-{identifiers['user_id']}@example.invalid",
                },
            )
            await connection.execute(
                text(
                    "INSERT INTO workspaces (id,name,owner_id,workspace_type) "
                    "VALUES (:workspace_id,'Ingestion Verify',:user_id,'team')"
                ),
                identifiers,
            )
            await connection.execute(
                text(
                    "INSERT INTO knowledge_bases "
                    "(id,workspace_id,name,description,embedding_model,status) "
                    "VALUES (:kb_id,:workspace_id,'Verify KB','','dev-embedding','active')"
                ),
                identifiers,
            )
            await connection.execute(
                text(
                    "INSERT INTO documents "
                    "(id,knowledge_base_id,filename,mime_type,current_version_id,status) "
                    "VALUES (:document_id,:kb_id,'history.txt','text/plain',"
                    ":version_id,'indexed')"
                ),
                identifiers,
            )
            await connection.execute(
                text(
                    "INSERT INTO document_versions "
                    "(id,document_id,version_no,file_path,file_hash,size_bytes,"
                    "page_count,is_current,parser_profile,parser_name,parse_warnings,"
                    "parse_metadata,scan_status,scanned_at) "
                    "VALUES (:version_id,:document_id,1,'/verify/history.txt',"
                    "'synthetic-history',64,1,true,'fast','text','[]'::jsonb,"
                    "'{}'::jsonb,'clean',now())"
                ),
                identifiers,
            )
            await connection.execute(
                text(
                    "INSERT INTO chunks "
                    "(id,document_id,document_version_id,knowledge_base_id,seq,content,"
                    "heading_path,page_from,page_to,char_start,char_end,token_count,"
                    "block_type,source_ref,parser_name,parse_confidence,content_hash,"
                    "block_metadata,embedding) "
                    "VALUES (:chunk_id,:document_id,:version_id,:kb_id,0,"
                    "'synthetic historical content','',1,1,0,28,4,'text','page:1',"
                    "'text',1.0,'synthetic-chunk','{}'::jsonb,CAST(:embedding AS vector))"
                ),
                {**identifiers, "embedding": embedding},
            )
    finally:
        await engine.dispose()
    return identifiers


async def _assert_head(url: URL) -> None:
    engine = create_async_engine(_async_driver_url(url))
    try:
        async with engine.connect() as connection:
            current = await connection.scalar(text("SELECT version_num FROM alembic_version"))
            if current != _HEAD:
                raise VerificationError(f"database is at {current}, expected {_HEAD}")
    finally:
        await engine.dispose()


async def _assert_historical_upgrade(url: URL, identifiers: dict[str, str]) -> dict[str, Any]:
    engine = create_async_engine(_async_driver_url(url))
    try:
        async with engine.connect() as connection:
            version = (
                await connection.execute(
                    text(
                        "SELECT quality_status,index_status,is_current "
                        "FROM document_versions WHERE id=:version_id"
                    ),
                    identifiers,
                )
            ).one()
            current_version = await connection.scalar(
                text("SELECT current_version_id FROM documents WHERE id=:document_id"),
                identifiers,
            )
            embedding_exists = await connection.scalar(
                text(
                    "SELECT embedding IS NOT NULL FROM chunks WHERE id=:chunk_id"
                ),
                identifiers,
            )
            index_names = set(
                await connection.scalars(
                    text(
                        "SELECT indexname FROM pg_indexes "
                        "WHERE schemaname=current_schema()"
                    )
                )
            )
            constraint_names = set(
                await connection.scalars(
                    text(
                        "SELECT constraint_name FROM information_schema.table_constraints "
                        "WHERE table_schema=current_schema()"
                    )
                )
            )
    finally:
        await engine.dispose()
    assertions = {
        "quality_unassessed": version.quality_status == "unassessed",
        "embedding_version_indexed": version.index_status == "indexed",
        "version_still_current": bool(version.is_current),
        "document_current_preserved": str(current_version) == identifiers["version_id"],
        "embedding_preserved": bool(embedding_exists),
        "active_job_unique_index": "uq_ingest_jobs_active_document_version" in index_names,
        "fingerprint_unique_constraint": (
            "uq_document_fingerprints_kb_kind_value" in constraint_names
        ),
    }
    if not all(assertions.values()):
        raise VerificationError("historical migration assertions failed")
    return assertions


async def verify_migrations() -> dict[str, Any]:
    base = _test_database_url()
    empty = _database_url(base, "empty")
    from_0034 = _database_url(base, "from_0034")
    historical = _database_url(base, "historical")
    for target in (empty, from_0034, historical):
        await _recreate_database(base, target)

    _run_alembic(empty, "upgrade", "head")
    await _assert_head(empty)

    _run_alembic(from_0034, "upgrade", "20260724_0034")
    _run_alembic(from_0034, "upgrade", "head")
    await _assert_head(from_0034)

    _run_alembic(historical, "upgrade", "20260724_0034")
    identifiers = await _seed_0034_history(historical)
    _run_alembic(historical, "upgrade", "head")
    await _assert_head(historical)
    historical_assertions = await _assert_historical_upgrade(historical, identifiers)
    _run_alembic(historical, "downgrade", "20260724_0034", expect_failure=True)
    await _assert_head(historical)
    return {
        "head": _HEAD,
        "databases": 3,
        "empty_to_head": True,
        "from_0034_to_head": True,
        "forward_only_downgrade_rejected": True,
        **historical_assertions,
    }


@contextmanager
def _clamav_settings(host: str, port: int):
    previous = {
        "enabled": settings.clamav_enabled,
        "host": settings.clamav_host,
        "port": settings.clamav_port,
    }
    settings.clamav_enabled = True
    settings.clamav_host = host
    settings.clamav_port = port
    try:
        yield
    finally:
        settings.clamav_enabled = previous["enabled"]
        settings.clamav_host = previous["host"]
        settings.clamav_port = previous["port"]


async def verify_antivirus() -> dict[str, Any]:
    host = os.getenv("CLAMAV_HOST", "127.0.0.1")
    port = int(os.getenv("CLAMAV_PORT", "3310"))
    with _clamav_settings(host, port):
        clean = await scan_with_clamav(b"anonymous verification payload")
        eicar_detected = False
        try:
            await scan_with_clamav(_EICAR)
        except MalwareDetected:
            eicar_detected = True
        if not eicar_detected:
            raise VerificationError("ClamAV did not detect EICAR")

    unreachable_rejected = False
    with _clamav_settings("127.0.0.1", 1):
        try:
            await scan_with_clamav(b"anonymous verification payload")
        except AntivirusUnavailable:
            unreachable_rejected = True
    if not unreachable_rejected:
        raise VerificationError("unavailable ClamAV did not fail closed")
    pending_recovery = await _verify_pending_scan_recovery(host, port)
    return {
        "scanner": clean.scanner,
        "safe_payload_accepted": True,
        "eicar_detected": True,
        "unavailable_failed_closed": True,
        **pending_recovery,
    }


class _PendingRows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _PendingScanSession:
    def __init__(self, document: Any, version: Any, job: Any) -> None:
        self.document = document
        self.version = version
        self.job = job
        self.commits = 0

    async def __aenter__(self) -> "_PendingScanSession":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        return False

    async def execute(self, statement) -> _PendingRows:
        scan_status = statement.compile().params.get("scan_status_1")
        if scan_status == "clean":
            rows = (
                [(self.job.id, self.job.type)]
                if self.version.scan_status == "clean"
                else []
            )
            return _PendingRows(rows)
        rows = (
            [
                (
                    self.job.id,
                    self.job.type,
                    self.document.id,
                    self.version.id,
                    self.version.file_path,
                )
            ]
            if self.version.scan_status == "pending"
            else []
        )
        return _PendingRows(rows)

    async def get(self, model, object_id, **kwargs):
        del kwargs
        for item in (self.document, self.version, self.job):
            if isinstance(item, model) and item.id == object_id:
                return item
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


async def _verify_pending_scan_recovery(host: str, port: int) -> dict[str, Any]:
    from app.models.document import Document, DocumentVersion
    from app.models.ingest_job import IngestJob
    from app.worker.tasks import scan_pending_uploads

    with tempfile.TemporaryDirectory() as directory:
        file_path = Path(directory) / "quarantined.txt"
        file_path.write_bytes(b"anonymous pending scan recovery")
        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="quarantined.txt",
            mime_type="text/plain",
            status="pending",
        )
        version = DocumentVersion(
            id=uuid.uuid4(),
            document_id=document.id,
            version_no=1,
            file_path=str(file_path),
            file_hash="synthetic-pending",
            scan_status="pending",
        )
        job = IngestJob(
            id=uuid.uuid4(),
            document_id=document.id,
            document_version_id=version.id,
            type="ingest",
            status="pending",
        )
        session = _PendingScanSession(document, version, job)
        enqueue = AsyncMock()
        with (
            patch("app.worker.tasks.SessionLocal", return_value=session),
            patch("app.worker.tasks.enqueue_ingest", new=enqueue),
        ):
            with _clamav_settings("127.0.0.1", 1):
                outage = await scan_pending_uploads({})
            if version.scan_status != "pending" or outage["queued"] != 0:
                raise VerificationError("scanner outage did not preserve pending state")
            enqueue.assert_not_awaited()

            with _clamav_settings(host, port):
                recovery = await scan_pending_uploads({})
            if version.scan_status != "clean" or recovery["queued"] != 1:
                raise VerificationError("pending scan did not recover after scanner return")
            enqueue.assert_awaited_once_with(str(job.id))
    return {
        "pending_preserved_during_outage": True,
        "pending_recovered_after_scanner_return": True,
        "recovery_enqueue_count": 1,
        "provider_calls_before_clean": 0,
    }


def _run_pytest(node_ids: tuple[str, ...]) -> dict[str, Any]:
    started = time.monotonic()
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *node_ids],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        env={**os.environ, "PYTHONPATH": "."},
    )
    if completed.returncode != 0:
        raise VerificationError("deterministic contract tests failed")
    return {
        "contract_groups": len(node_ids),
        "duration_seconds": round(time.monotonic() - started, 6),
        "passed": True,
    }


async def verify_governance() -> dict[str, Any]:
    return await asyncio.to_thread(
        _run_pytest,
        (
            "tests/test_ingestion_governance.py",
            "tests/test_review_hardening.py",
            "tests/test_deletion_cleanup.py",
            "tests/test_ingestion_pipeline.py",
        ),
    )


async def verify_faults() -> dict[str, Any]:
    return await asyncio.to_thread(
        _run_pytest,
        (
            "tests/test_antivirus.py",
            "tests/test_provider_resilience.py",
            "tests/test_worker_queue.py",
            "tests/test_regenerate_and_jobs.py",
        ),
    )


_SCENARIOS: dict[str, Callable[[], Awaitable[dict[str, Any]]]] = {
    "migration": verify_migrations,
    "antivirus": verify_antivirus,
    "governance": verify_governance,
    "faults": verify_faults,
}


async def _execute(requested: str) -> dict[str, Any]:
    names = tuple(_SCENARIOS) if requested == "all" else (requested,)
    results: dict[str, Any] = {}
    for name in names:
        started = time.monotonic()
        assertions = await _SCENARIOS[name]()
        results[name] = {
            "status": "passed",
            "duration_seconds": round(time.monotonic() - started, 6),
            "assertions": assertions,
        }
    return {
        "schema_version": "ingestion-governance-verification-v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "status": "passed",
        "scenario": requested,
        "results": results,
    }


def _safe_error(exc: Exception) -> str:
    return str(exc) if isinstance(exc, VerificationError) else type(exc).__name__


def main() -> None:
    evidence_root = os.getenv("EVIDENCE_DIR")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "scenario",
        choices=(*_SCENARIOS, "all"),
        help="verification scenario to execute",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=(
            Path(evidence_root) / "ingestion-governance.json"
            if evidence_root
            else None
        ),
        help="write sanitized JSON evidence to this path",
    )
    args = parser.parse_args()
    try:
        report = asyncio.run(_execute(args.scenario))
    except Exception as exc:
        report = {
            "schema_version": "ingestion-governance-verification-v1",
            "generated_at": datetime.now(UTC).isoformat(),
            "status": "failed",
            "scenario": args.scenario,
            "error": _safe_error(exc),
        }
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                json.dumps(report, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        raise SystemExit(1) from exc
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
