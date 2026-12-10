"""HTTP client for the optional standalone MinerU parsing service."""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
import mimetypes
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.ingestion.base import Block, ParsedDocument
from app.config import settings


class MineruError(RuntimeError):
    """Base error raised when the MinerU service cannot produce a result."""


class MineruUnavailable(MineruError):
    """The service is disabled, unreachable, or reports an unavailable backend."""


class MineruResultInvalid(MineruError):
    """The service response is not a valid canonical parse result."""


ProgressCallback = Callable[[int], Awaitable[None]]


@dataclass(frozen=True)
class MineruParseResult:
    parsed: ParsedDocument
    engine: str
    engine_version: str
    request_id: str
    artifacts: list[dict[str, Any]]


def _setting(runtime_settings: dict[str, Any] | None, key: str, default: Any) -> Any:
    if runtime_settings is not None and runtime_settings.get(key) is not None:
        return runtime_settings[key]
    return getattr(settings, key, default)


def _base_url(runtime_settings: dict[str, Any] | None) -> str:
    return str(
        _setting(runtime_settings, "mineru_service_url", "http://mineru:8090")
    ).rstrip("/")


def _as_page(value: Any) -> int:
    try:
        page = int(value)
    except (TypeError, ValueError):
        return 0
    return page + 1 if page == 0 else page


def _heading_path(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if value:
        return [str(value)]
    return []


def _canonical_payload(payload: dict[str, Any]) -> dict[str, Any]:
    result = payload.get("result")
    if isinstance(result, dict):
        return result
    return payload


def _normalize(payload: dict[str, Any], *, filename: str) -> MineruParseResult:
    data = _canonical_payload(payload)
    raw_blocks = data.get("blocks") or data.get("content_list") or []
    if not isinstance(raw_blocks, list):
        raise MineruResultInvalid("mineru_blocks_invalid")
    blocks: list[Block] = []
    for index, row in enumerate(raw_blocks):
        if not isinstance(row, dict):
            continue
        text = str(row.get("text") or row.get("content") or "").strip()
        block_type = str(row.get("type") or row.get("block_type") or "text")
        if not text and block_type not in {"image", "figure", "chart", "table"}:
            continue
        metadata = dict(row.get("metadata") or {})
        metadata.setdefault("mineru_block_index", index)
        asset_ref = row.get("asset_ref") or row.get("file_ref") or row.get("image_path")
        source_ref = str(row.get("source_ref") or asset_ref or filename)
        try:
            confidence = float(row.get("confidence", row.get("score", 1.0)) or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        raw_page = row.get("page")
        if raw_page is None:
            try:
                raw_page = int(row.get("page_idx", 0)) + 1
            except (TypeError, ValueError):
                raw_page = 0
        blocks.append(
            Block(
                text=text or f"{block_type} asset",
                heading_path=_heading_path(row.get("heading_path") or row.get("heading")),
                page=_as_page(raw_page),
                block_type=block_type,
                bbox=row.get("bbox"),
                asset_ref=str(asset_ref) if asset_ref else None,
                confidence=max(0.0, min(1.0, confidence)),
                parser_name=str(data.get("engine") or "mineru"),
                source_ref=source_ref,
                metadata=metadata,
            )
        )
    if not blocks:
        raise MineruResultInvalid("mineru_empty_blocks")
    assets = data.get("assets") or []
    if not isinstance(assets, list):
        assets = []
    # finding-20: warnings may be a list, a string, or missing. A bare string
    # would otherwise be iterated character-by-character below.
    raw_warnings = data.get("warnings")
    if isinstance(raw_warnings, str):
        warnings_list = [raw_warnings] if raw_warnings.strip() else []
    elif isinstance(raw_warnings, list):
        warnings_list = [str(item) for item in raw_warnings]
    else:
        warnings_list = []
    parsed = ParsedDocument(
        blocks=blocks,
        page_count=int(data.get("page_count") or max((block.page for block in blocks), default=0)),
        parser_name=str(data.get("engine") or "mineru"),
        warnings=warnings_list,
        metadata={
            "mineru_assets": assets,
            "mineru_artifacts": data.get("artifacts") or [],
            "mineru_request_id": str(data.get("request_id") or payload.get("request_id") or ""),
            "mineru_fallback_engine": data.get("fallback_engine"),
        },
    )
    return MineruParseResult(
        parsed=parsed,
        engine=str(data.get("engine") or payload.get("engine") or "mineru"),
        engine_version=str(data.get("engine_version") or payload.get("engine_version") or "unknown"),
        request_id=str(data.get("request_id") or payload.get("request_id") or ""),
        artifacts=[item for item in data.get("artifacts", []) or [] if isinstance(item, dict)],
    )


class MineruClient:
    def __init__(self, runtime_settings: dict[str, Any] | None = None):
        self.runtime_settings = runtime_settings or {}
        self.enabled = bool(_setting(self.runtime_settings, "mineru_enabled", False))
        self.timeout = float(_setting(self.runtime_settings, "mineru_request_timeout_seconds", 900))
        self.poll_seconds = float(_setting(self.runtime_settings, "mineru_poll_seconds", 2.0))
        self.max_pages = int(_setting(self.runtime_settings, "mineru_max_pages_per_document", 500) or 500)

    async def parse(
        self,
        data: bytes,
        *,
        filename: str,
        mode: str,
        idempotency_key: str,
        mime_type: str | None = None,
        progress_cb: ProgressCallback | None = None,
    ) -> MineruParseResult:
        if not self.enabled:
            raise MineruUnavailable("mineru_disabled")
        url = f"{_base_url(self.runtime_settings)}/v1/parse-jobs"
        timeout = httpx.Timeout(self.timeout, connect=min(30.0, self.timeout))
        headers = {"Idempotency-Key": idempotency_key}
        form = {
            "mode": mode,
            "max_pages": str(self.max_pages),
            "generate_visual_assets": "true",
        }
        content_type = mime_type or mimetypes.guess_type(filename)[0] or "application/pdf"
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    url,
                    headers=headers,
                    data=form,
                    files={"file": (filename, data, content_type)},
                )
                if response.status_code in {200, 201}:
                    if progress_cb is not None:
                        await progress_cb(70)
                    return _normalize(response.json(), filename=filename)
                if response.status_code not in {202, 303}:
                    raise MineruUnavailable(f"mineru_http_{response.status_code}")
                job = response.json()
                job_id = str(job.get("job_id") or job.get("id") or "")
                if not job_id:
                    raise MineruResultInvalid("mineru_job_id_missing")
                if progress_cb is not None:
                    await progress_cb(25)
                return await self._poll(
                    client, job_id, filename=filename, progress_cb=progress_cb
                )
        except MineruError:
            raise
        except (httpx.HTTPError, asyncio.TimeoutError) as exc:
            raise MineruUnavailable("mineru_unavailable") from exc
        except (ValueError, TypeError) as exc:
            raise MineruResultInvalid("mineru_response_invalid") from exc

    async def _poll(
        self,
        client: httpx.AsyncClient,
        job_id: str,
        *,
        filename: str,
        progress_cb: ProgressCallback | None = None,
    ) -> MineruParseResult:
        deadline = asyncio.get_running_loop().time() + self.timeout
        status_url = f"{_base_url(self.runtime_settings)}/v1/parse-jobs/{job_id}"
        result_url = f"{status_url}/result"
        while asyncio.get_running_loop().time() < deadline:
            response = await client.get(status_url)
            if response.status_code >= 400:
                raise MineruUnavailable(f"mineru_status_http_{response.status_code}")
            status = response.json()
            state = str(status.get("status") or "").lower()
            if progress_cb is not None:
                try:
                    service_progress = max(0, min(100, int(status.get("progress") or 0)))
                except (TypeError, ValueError):
                    service_progress = 0
                await progress_cb(25 + int(45 * service_progress / 100))
            if state in {"completed", "succeeded", "success"}:
                result = await client.get(result_url)
                result.raise_for_status()
                return _normalize(result.json(), filename=filename)
            if state in {"failed", "error", "cancelled"}:
                raise MineruUnavailable(f"mineru_job_{state}")
            await asyncio.sleep(self.poll_seconds)
        raise MineruUnavailable("mineru_timeout")
