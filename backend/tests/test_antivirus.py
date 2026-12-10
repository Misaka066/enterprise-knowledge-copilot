import asyncio
import struct
import unittest

from app.config import settings
from app.ingestion.antivirus import (
    AntivirusUnavailable,
    MalwareDetected,
    scan_with_clamav,
)


class ClamavClientTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original = {
            "clamav_enabled": settings.clamav_enabled,
            "clamav_host": settings.clamav_host,
            "clamav_port": settings.clamav_port,
            "clamav_connect_timeout_seconds": settings.clamav_connect_timeout_seconds,
            "clamav_scan_timeout_seconds": settings.clamav_scan_timeout_seconds,
        }
        settings.clamav_enabled = True
        settings.clamav_host = "127.0.0.1"
        settings.clamav_connect_timeout_seconds = 0.2
        settings.clamav_scan_timeout_seconds = 0.5

    async def asyncTearDown(self):
        for key, value in self.original.items():
            setattr(settings, key, value)

    async def _server(self, response: bytes):
        received = bytearray()

        async def handler(reader, writer):
            self.assertEqual(b"zINSTREAM\0", await reader.readexactly(10))
            while True:
                size = struct.unpack("!I", await reader.readexactly(4))[0]
                if size == 0:
                    break
                received.extend(await reader.readexactly(size))
            writer.write(response + b"\0")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        settings.clamav_port = server.sockets[0].getsockname()[1]
        return server, received

    async def test_streams_bytes_and_accepts_clean_response(self):
        server, received = await self._server(b"stream: OK")
        async with server:
            result = await scan_with_clamav(b"safe-content")

        self.assertEqual(b"safe-content", bytes(received))
        self.assertEqual("clamav-instream", result.scanner)

    async def test_blocks_clamav_signature_without_exposing_payload(self):
        server, _ = await self._server(b"stream: Eicar-Signature FOUND")
        async with server:
            with self.assertRaisesRegex(MalwareDetected, "malware_detected"):
                await scan_with_clamav(b"test-payload")

    async def test_unavailable_scanner_fails_closed(self):
        settings.clamav_port = 1

        with self.assertRaisesRegex(AntivirusUnavailable, "clamav_unavailable"):
            await scan_with_clamav(b"safe-content")
