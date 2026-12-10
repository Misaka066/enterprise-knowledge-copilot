"""ClamAV INSTREAM client used before original bytes enter parsing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import struct

from app.config import settings


class AntivirusUnavailable(RuntimeError):
    pass


class MalwareDetected(ValueError):
    def __init__(self, signature: str) -> None:
        self.signature = signature
        super().__init__("malware_detected")


@dataclass(frozen=True)
class AntivirusResult:
    scanner: str
    response: str


async def scan_with_clamav(data: bytes) -> AntivirusResult:
    if not settings.clamav_enabled:
        return AntivirusResult(scanner="builtin-only", response="disabled")
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(settings.clamav_host, settings.clamav_port),
            timeout=settings.clamav_connect_timeout_seconds,
        )
    except (OSError, TimeoutError) as exc:
        raise AntivirusUnavailable("clamav_unavailable") from exc
    try:
        writer.write(b"zINSTREAM\0")
        chunk_size = max(1024, min(settings.clamav_stream_chunk_bytes, 1024 * 1024))
        for offset in range(0, len(data), chunk_size):
            chunk = data[offset : offset + chunk_size]
            writer.write(struct.pack("!I", len(chunk)))
            writer.write(chunk)
            await writer.drain()
        writer.write(struct.pack("!I", 0))
        await writer.drain()
        response_bytes = await asyncio.wait_for(
            reader.readuntil(b"\0"),
            timeout=settings.clamav_scan_timeout_seconds,
        )
    except (OSError, TimeoutError, asyncio.IncompleteReadError) as exc:
        raise AntivirusUnavailable("clamav_scan_failed") from exc
    finally:
        writer.close()
        await writer.wait_closed()
    response = response_bytes.rstrip(b"\0\n").decode("utf-8", errors="replace")
    if response.endswith(" OK"):
        return AntivirusResult(scanner="clamav-instream", response="OK")
    if " FOUND" in response:
        signature = response.rsplit(" FOUND", 1)[0].split(":", 1)[-1].strip()
        raise MalwareDetected(signature or "unknown")
    raise AntivirusUnavailable("clamav_invalid_response")
