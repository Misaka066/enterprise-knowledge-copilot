"""Read-only preflight checks for the real-provider evaluation rerun."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings
from app.evaluation.suite import load_evaluation_suite


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SUITE = ROOT / "evals" / "real_provider_it_ops_v1.json"
_VECTOR_DIM_RE = re.compile(r"\bvector\((\d+)\)")


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    detail: str
    data: dict[str, Any]

    @property
    def passed(self) -> bool:
        return self.status == "passed"


def _safe_database_url(raw: str) -> str:
    try:
        return make_url(raw).render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001 - preflight output must not leak raw URL
        return "[unparseable]"


def _vector_dimension(atttypmod: int | None, formatted_type: str | None) -> int | None:
    if formatted_type:
        match = _VECTOR_DIM_RE.search(formatted_type)
        if match:
            return int(match.group(1))
    if isinstance(atttypmod, int) and atttypmod > 0:
        return atttypmod
    return None


def _dimension_check(
    *, actual_dim: int | None, expected_dim: int, formatted_type: str | None
) -> CheckResult:
    if actual_dim == expected_dim:
        return CheckResult(
            "embedding_dimension",
            "passed",
            f"chunks.embedding is {formatted_type or actual_dim}",
            {"actual_dim": actual_dim, "expected_dim": expected_dim},
        )
    return CheckResult(
        "embedding_dimension",
        "failed",
        f"chunks.embedding dim={actual_dim}, expected={expected_dim}",
        {"actual_dim": actual_dim, "expected_dim": expected_dim, "type": formatted_type},
    )


def _fingerprint_state_check(
    state: dict[str, int], *, allow_existing_fingerprints: bool
) -> CheckResult:
    if allow_existing_fingerprints:
        return CheckResult(
            "document_fingerprints",
            "passed",
            "existing fingerprint state explicitly allowed",
            state,
        )
    dirty = state["total_fingerprints"] or state["corpus_versions"]
    if dirty:
        return CheckResult(
            "document_fingerprints",
            "failed",
            "database is not clean for a fresh rerun",
            state,
        )
    return CheckResult(
        "document_fingerprints",
        "passed",
        "no existing fingerprints or suite corpus versions",
        state,
    )


async def _load_embedding_dimension(connection) -> tuple[int | None, str | None]:
    row = (
        await connection.execute(
            text(
                """
                SELECT a.atttypmod, format_type(a.atttypid, a.atttypmod) AS formatted_type
                FROM pg_attribute a
                JOIN pg_class c ON c.oid = a.attrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = current_schema()
                  AND c.relname = 'chunks'
                  AND a.attname = 'embedding'
                  AND NOT a.attisdropped
                LIMIT 1
                """
            )
        )
    ).mappings().first()
    if row is None:
        return None, None
    formatted = str(row["formatted_type"]) if row["formatted_type"] is not None else None
    return _vector_dimension(row["atttypmod"], formatted), formatted


async def _load_fingerprint_state(
    connection, *, corpus_sha256: str, kb_id: str | None
) -> dict[str, int]:
    kb_filter = "AND d.knowledge_base_id = CAST(:kb_id AS uuid)" if kb_id else ""
    params = {"corpus_sha256": corpus_sha256, "kb_id": kb_id}
    total_fingerprints = await connection.scalar(
        text(
            f"""
            SELECT count(*)
            FROM document_fingerprints fp
            JOIN document_versions dv ON dv.id = fp.document_version_id
            JOIN documents d ON d.id = dv.document_id
            WHERE true {kb_filter}
            """
        ),
        params,
    )
    corpus_versions = await connection.scalar(
        text(
            f"""
            SELECT count(*)
            FROM document_versions dv
            JOIN documents d ON d.id = dv.document_id
            WHERE dv.file_hash = :corpus_sha256 {kb_filter}
            """
        ),
        params,
    )
    current_corpus_versions = await connection.scalar(
        text(
            f"""
            SELECT count(*)
            FROM document_versions dv
            JOIN documents d ON d.id = dv.document_id
            WHERE dv.file_hash = :corpus_sha256
              AND dv.is_current IS true {kb_filter}
            """
        ),
        params,
    )
    corpus_fingerprints = await connection.scalar(
        text(
            f"""
            SELECT count(*)
            FROM document_fingerprints fp
            JOIN document_versions dv ON dv.id = fp.document_version_id
            JOIN documents d ON d.id = dv.document_id
            WHERE dv.file_hash = :corpus_sha256 {kb_filter}
            """
        ),
        params,
    )
    return {
        "total_fingerprints": int(total_fingerprints or 0),
        "corpus_versions": int(corpus_versions or 0),
        "current_corpus_versions": int(current_corpus_versions or 0),
        "corpus_fingerprints": int(corpus_fingerprints or 0),
    }


async def run_preflight(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    suite = load_evaluation_suite(args.suite, split=getattr(args, "split", None))
    engine = create_async_engine(args.database_url, pool_pre_ping=True)
    try:
        async with engine.connect() as connection:
            actual_dim, formatted_type = await _load_embedding_dimension(connection)
            fingerprint_state = await _load_fingerprint_state(
                connection,
                corpus_sha256=suite.corpus_sha256,
                kb_id=args.kb_id,
            )
    finally:
        await engine.dispose()
    checks = [
        _dimension_check(
            actual_dim=actual_dim,
            expected_dim=args.expected_embedding_dim,
            formatted_type=formatted_type,
        ),
        _fingerprint_state_check(
            fingerprint_state,
            allow_existing_fingerprints=args.allow_existing_fingerprints,
        ),
    ]
    payload = {
        "status": "passed" if all(check.passed for check in checks) else "failed",
        "database_url": _safe_database_url(args.database_url),
        "suite": {
            "name": suite.suite_name,
            "version": suite.version,
            "dataset_hash": suite.dataset_hash,
            "corpus_sha256": suite.corpus_sha256,
        },
        "checks": [asdict(check) for check in checks],
    }
    return payload, 0 if payload["status"] == "passed" else 1


def _args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="read-only DB preflight for real-provider evaluation"
    )
    parser.add_argument("--suite", default=str(DEFAULT_SUITE))
    parser.add_argument(
        "--split",
        choices=("dev", "holdout"),
        help="split of a multi-document suite; the split is part of the dataset identity",
    )
    parser.add_argument("--database-url", default=settings.database_url)
    parser.add_argument("--expected-embedding-dim", type=int, default=settings.embedding_dim)
    parser.add_argument("--kb-id")
    parser.add_argument("--allow-existing-fingerprints", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser.parse_args()


async def main() -> int:
    args = _args()
    payload, status = await run_preflight(args)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for check in payload["checks"]:
            marker = "OK" if check["status"] == "passed" else "FAIL"
            print(f"[{marker}] {check['name']}: {check['detail']}")
    return status


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
