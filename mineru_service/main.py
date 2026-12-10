"""Small HTTP wrapper around MinerU.

The application backend talks to this service through a stable job API.  The
wrapper deliberately owns MinerU's version-specific output parsing so the
backend only consumes canonical blocks/assets.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any
import uuid

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse


app = FastAPI(title="MinerU Parser Service", version=os.getenv("MINERU_SERVICE_VERSION", "0.1.0"))
_JOBS: dict[str, "Job"] = {}
_IDEMPOTENCY: dict[str, str] = {}
_LOCK = asyncio.Lock()
_SEMAPHORE = asyncio.Semaphore(max(1, int(os.getenv("MINERU_MAX_CONCURRENT_JOBS", "1"))))
_MAX_INLINE_ARTIFACT_BYTES = 5 * 1024 * 1024


@dataclass
class Job:
    job_id: str
    request_id: str
    filename: str
    mode: str
    created_at: float = field(default_factory=time.monotonic)
    status: str = "pending"
    progress: int = 0
    result: dict[str, Any] | None = None
    error: str | None = None


def _cleanup_expired_jobs() -> None:
    ttl = max(60, int(os.getenv("MINERU_ARTIFACT_TTL_SECONDS", "3600")))
    cutoff = time.monotonic() - ttl
    expired = {
        job_id
        for job_id, job in _JOBS.items()
        if job.created_at < cutoff and job.status in {"completed", "failed"}
    }
    for job_id in expired:
        _JOBS.pop(job_id, None)
    for key, job_id in list(_IDEMPOTENCY.items()):
        if job_id in expired:
            _IDEMPOTENCY.pop(key, None)


def _hash_file(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _find_content_list(output_dir: Path) -> Path | None:
    candidates = sorted(output_dir.rglob("*_content_list_v2.json"))
    candidates += sorted(output_dir.rglob("*_content_list.json"))
    return candidates[0] if candidates else None


def _attach_artifact_payloads(result: dict[str, Any], output_dir: Path) -> None:
    """Make small service artifacts transferable before the temp dir is removed."""

    def resolve_ref(ref: str) -> Path | None:
        candidate = (output_dir / ref).resolve()
        try:
            candidate.relative_to(output_dir.resolve())
        except ValueError:
            return None
        if candidate.is_file():
            return candidate
        # MinerU content-list entries often use an image path relative to the
        # document's ``auto`` subdirectory, while the JSON artifact itself is
        # nested one level higher. Resolve an unambiguous suffix match so the
        # image can be transferred instead of silently becoming unavailable.
        matches = sorted(
            path
            for path in output_dir.rglob(Path(ref).name)
            if path.is_file()
            and str(path.relative_to(output_dir)).endswith(ref.lstrip("/"))
        )
        if len(matches) == 1:
            return matches[0]
        return None

    records = [
        item
        for item in [*(result.get("assets") or []), *(result.get("artifacts") or [])]
        if isinstance(item, dict)
    ]
    for item in records:
        ref = str(item.get("file_ref") or "")
        if not ref:
            continue
        candidate = resolve_ref(ref)
        if candidate is None:
            continue
        item["file_ref"] = str(candidate.relative_to(output_dir))
        raw = candidate.read_bytes()
        item["sha256"] = hashlib.sha256(raw).hexdigest()
        if len(raw) <= _MAX_INLINE_ARTIFACT_BYTES:
            item["content_base64"] = base64.b64encode(raw).decode("ascii")


def _text_from_row(row: dict[str, Any]) -> str:
    for key in ("text", "content", "table_body", "image_caption", "image_footnote"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    content = row.get("content")
    if isinstance(content, dict):
        for key in ("html", "table_body", "image_caption", "image_footnote"):
            value = content.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        paragraph_content = content.get("paragraph_content")
        if isinstance(paragraph_content, list):
            parts = [
                str(item.get("content", "")).strip()
                for item in paragraph_content
                if isinstance(item, dict) and str(item.get("content", "")).strip()
            ]
            if parts:
                return "".join(parts)
        for key in ("table_caption", "table_footnote", "image_caption", "image_footnote"):
            values = content.get(key)
            if isinstance(values, list):
                parts = [str(item).strip() for item in values if str(item).strip()]
                if parts:
                    return " ".join(parts)
    return ""


def _flatten_content_rows(payload: Any) -> list[dict[str, Any]]:
    """MinerU 3.x may wrap each page's content list in an outer list."""

    if isinstance(payload, dict):
        payload = payload.get("blocks") or payload.get("content_list") or []
    if not isinstance(payload, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in payload:
        if isinstance(item, dict):
            rows.append(item)
        elif isinstance(item, list):
            rows.extend(_flatten_content_rows(item))
    return rows


def _normalize_content_list(payload: Any, *, engine: str, request_id: str) -> dict[str, Any]:
    rows = _flatten_content_rows(payload)
    blocks: list[dict[str, Any]] = []
    assets: list[dict[str, Any]] = []
    max_page = 0
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        raw_type = str(row.get("type") or row.get("block_type") or "text").lower()
        block_type = {
            "image_body": "image",
            "image": "image",
            "table": "table",
            "table_body": "table",
            "chart": "chart",
        }.get(raw_type, "text")
        page = row.get("page")
        try:
            if page is None:
                page = int(row.get("page_idx", 0)) + 1
            else:
                page = int(page)
        except (TypeError, ValueError):
            page = 0
        max_page = max(max_page, page)
        text = _text_from_row(row)
        content = row.get("content") if isinstance(row.get("content"), dict) else {}
        image_source = content.get("image_source") if isinstance(content, dict) else {}
        asset_ref = (
            row.get("img_path")
            or row.get("image_path")
            or row.get("file_ref")
            or (image_source.get("path") if isinstance(image_source, dict) else None)
        )
        block = {
            "page": page,
            "type": block_type,
            "text": text or f"{block_type} asset",
            "heading_path": row.get("heading_path") or row.get("heading") or [],
            "bbox": row.get("bbox"),
            "confidence": float(row.get("confidence", row.get("score", 1.0)) or 0.0),
            "source_ref": str(asset_ref or f"{engine}:block:{index}"),
            "asset_ref": str(asset_ref) if asset_ref else None,
            "metadata": {"mineru_block_index": index},
        }
        blocks.append(block)
        if block_type in {"image", "chart", "table"} or asset_ref:
            assets.append(
                {
                    "asset_type": block_type,
                    "page": page,
                    "bbox": row.get("bbox"),
                    "file_ref": str(asset_ref or ""),
                    "text": text,
                    "confidence": block["confidence"],
                    "source_ref": block["source_ref"],
                    "metadata": {"mineru_block_index": index},
                }
            )
    if not blocks:
        raise RuntimeError("mineru_output_empty")
    return {
        "request_id": request_id,
        "engine": engine,
        "engine_version": os.getenv("MINERU_VERSION", "unknown"),
        "page_count": max_page,
        "blocks": blocks,
        "assets": assets,
        "warnings": [],
        "artifacts": [],
    }


def _run_local(input_path: Path, output_dir: Path, mode: str, request_id: str) -> dict[str, Any]:
    # The standalone image intentionally guarantees the CPU pipeline.  A VLM
    # job is only remote when MINERU_BACKEND=remote; local mode therefore uses
    # pipeline and reports the capability downgrade in warnings.
    backend = "pipeline"
    command = os.getenv("MINERU_CLI", "mineru")
    completed = subprocess.run(
        [command, "-p", str(input_path), "-o", str(output_dir), "-b", backend],
        capture_output=True,
        text=True,
        timeout=int(os.getenv("MINERU_LOCAL_TIMEOUT_SECONDS", "900")),
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"mineru_cli_failed:{completed.returncode}")
    content_list = _find_content_list(output_dir)
    if content_list is None:
        markdown = next(iter(sorted(output_dir.rglob("*.md"))), None)
        if markdown is None:
            raise RuntimeError("mineru_output_missing")
        payload = [{"type": "text", "page_idx": 0, "text": markdown.read_text(encoding="utf-8", errors="replace")}]
    else:
        payload = json.loads(content_list.read_text(encoding="utf-8"))
    result = _normalize_content_list(payload, engine=f"mineru_{backend}", request_id=request_id)
    result["artifacts"] = [
        {"type": "mineru_json", "file_ref": str(content_list.relative_to(output_dir))}
    ] if content_list else []
    _attach_artifact_payloads(result, output_dir)
    return result


async def _run_remote(data: bytes, filename: str, mode: str, request_id: str) -> dict[str, Any]:
    url = os.getenv("MINERU_REMOTE_URL", "").strip()
    if not url:
        raise RuntimeError("mineru_remote_not_configured")
    timeout = float(os.getenv("MINERU_REMOTE_TIMEOUT_SECONDS", "900"))
    headers = {}
    api_key = os.getenv("MINERU_REMOTE_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            url,
            headers=headers,
            data={"mode": mode, "request_id": request_id},
            files={
                "file": (
                    filename,
                    data,
                    mimetypes.guess_type(filename)[0] or "application/pdf",
                )
            },
        )
        response.raise_for_status()
    payload = response.json()
    if isinstance(payload, list):
        return _normalize_content_list(
            payload, engine="mineru_remote", request_id=request_id
        )
    if not isinstance(payload, dict):
        raise RuntimeError("mineru_remote_invalid_response")
    # Remote providers are allowed to return MinerU's content_list shape or
    # the wrapper's canonical blocks shape.  Normalize both here so the
    # backend never needs to know which remote API was configured.
    if payload.get("blocks") or payload.get("content_list"):
        normalized = _normalize_content_list(
            payload, engine=str(payload.get("engine") or "mineru_remote"), request_id=request_id
        )
        normalized["engine_version"] = str(payload.get("engine_version") or "remote")
        if isinstance(payload.get("page_count"), int):
            normalized["page_count"] = payload["page_count"]
        if isinstance(payload.get("assets"), list) and payload["assets"]:
            normalized["assets"] = [
                item for item in payload["assets"] if isinstance(item, dict)
            ]
        normalized["warnings"] = [str(item) for item in payload.get("warnings", []) or []]
        normalized["artifacts"] = [
            item for item in payload.get("artifacts", []) or [] if isinstance(item, dict)
        ]
        return normalized
    payload.setdefault("request_id", request_id)
    payload.setdefault("engine", "mineru_remote")
    return payload


async def _execute(job: Job, data: bytes) -> None:
    async with _SEMAPHORE:
        job.status = "running"
        job.progress = 10
        tmp_dir = Path(tempfile.mkdtemp(prefix="mineru-job-"))
        try:
            input_path = tmp_dir / job.filename
            input_path.write_bytes(data)
            output_dir = tmp_dir / "output"
            output_dir.mkdir()
            backend = os.getenv("MINERU_BACKEND", "pipeline").strip().lower()
            # Only visually difficult jobs use the optional remote VLM.  A
            # pipeline job remains local even when remote mode is enabled, and
            # a remote failure gets one local pipeline retry before the backend
            # client falls back to its PyMuPDF preflight result.
            if backend == "remote" and job.mode == "vlm":
                try:
                    result = await _run_remote(data, job.filename, job.mode, job.request_id)
                except Exception as exc:  # noqa: BLE001 - preserve fallback reason
                    result = await asyncio.to_thread(
                        _run_local, input_path, output_dir, "pipeline", job.request_id
                    )
                    result.setdefault("warnings", []).append("mineru_remote_vlm_failed")
                    result["fallback_engine"] = "mineru_pipeline"
                    result.setdefault("metadata", {})["remote_error_type"] = type(exc).__name__
            else:
                result = await asyncio.to_thread(
                    _run_local, input_path, output_dir, "pipeline", job.request_id
                )
                if job.mode == "vlm":
                    result.setdefault("warnings", []).append(
                        "mineru_vlm_unavailable_local_pipeline"
                    )
                    result["fallback_engine"] = "mineru_pipeline"
            job.result = result
            job.progress = 100
            job.status = "completed"
        except Exception as exc:  # noqa: BLE001 - job error is returned without file contents
            job.error = str(exc).splitlines()[0][:240]
            job.status = "failed"
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    _cleanup_expired_jobs()
    backend = os.getenv("MINERU_BACKEND", "pipeline")
    return {
        "status": "ok",
        "backend": backend,
        "pipeline": shutil.which(os.getenv("MINERU_CLI", "mineru")) is not None,
        "remote_configured": bool(os.getenv("MINERU_REMOTE_URL", "").strip()),
    }


@app.post("/v1/parse-jobs", status_code=202)
async def create_parse_job(
    file: UploadFile = File(...),
    mode: str = Form("pipeline"),
    max_pages: int = Form(500),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    _cleanup_expired_jobs()
    if mode not in {"pipeline", "vlm"}:
        raise HTTPException(status_code=400, detail="unsupported_mode")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="empty_file")
    configured_max = int(os.getenv("MINERU_MAX_PAGES_PER_DOCUMENT", "500"))
    if max_pages < 1 or max_pages > configured_max:
        raise HTTPException(status_code=400, detail="invalid_max_pages")
    key = idempotency_key or _hash_file(data)
    async with _LOCK:
        existing_id = _IDEMPOTENCY.get(key)
        if existing_id and existing_id in _JOBS:
            job = _JOBS[existing_id]
            return JSONResponse(status_code=202, content={"job_id": job.job_id, "request_id": job.request_id})
        job = Job(job_id=str(uuid.uuid4()), request_id=str(uuid.uuid4()), filename=Path(file.filename or "document.pdf").name, mode=mode)
        _JOBS[job.job_id] = job
        _IDEMPOTENCY[key] = job.job_id
    asyncio.create_task(_execute(job, data))
    return JSONResponse(status_code=202, content={"job_id": job.job_id, "request_id": job.request_id})


@app.get("/v1/parse-jobs/{job_id}")
async def get_parse_job(job_id: str) -> dict[str, Any]:
    job = _JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job_not_found")
    return {"job_id": job.job_id, "request_id": job.request_id, "status": job.status, "progress": job.progress, "error": job.error}


@app.get("/v1/parse-jobs/{job_id}/result")
async def get_parse_result(job_id: str) -> dict[str, Any]:
    job = _JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job_not_found")
    if job.status != "completed" or job.result is None:
        raise HTTPException(status_code=409, detail=job.error or "job_not_completed")
    return job.result


@app.delete("/v1/parse-jobs/{job_id}", status_code=204)
async def delete_parse_job(job_id: str) -> None:
    _JOBS.pop(job_id, None)
    for key, value in list(_IDEMPOTENCY.items()):
        if value == job_id:
            _IDEMPOTENCY.pop(key, None)
