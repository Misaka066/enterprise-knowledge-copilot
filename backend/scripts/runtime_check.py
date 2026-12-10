"""运行验收前置检查。

运行:
    cd backend
    .venv/Scripts/python -m scripts.runtime_check
"""
import asyncio
import os
import shutil
import socket
import urllib.error
import urllib.request

from sqlalchemy import text

from app.config import settings
from app.db import engine
from app.providers.registry import get_embedder, get_llm


def _status(name: str, ok: bool, detail: str) -> bool:
    marker = "OK" if ok else "FAIL"
    print(f"[{marker}] {name}: {detail}")
    return ok


def _command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def _tcp_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _http_get(url: str, timeout: float = 3.0) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status == 200, response.read().decode("utf-8")[:200]
    except (OSError, urllib.error.URLError) as exc:
        return False, str(exc)


async def _check_provider() -> bool:
    vectors = await get_embedder().embed(["运行验收", "知识库"])
    ok = bool(vectors) and len(vectors[0]) == settings.embedding_dim
    if not ok:
        return _status(
            "model provider",
            False,
            f"embedding dim={len(vectors[0]) if vectors else 0}, expected={settings.embedding_dim}",
        )

    chunks: list[str] = []
    async for delta in get_llm().stream(
        [
            {
                "role": "user",
                "content": "知识库片段:\n[1]\n内容: 运行验收\n\n用户问题:\n是否可运行?",
            }
        ]
    ):
        chunks.append(delta)
    answer = "".join(chunks)
    return _status("model provider", "[1]" in answer, f"{settings.llm_provider}/{settings.embedding_provider}")


async def _check_db() -> bool:
    try:
        async with engine.connect() as conn:
            await conn.execute(text("select 1"))
        return _status("database", True, settings.database_url)
    except Exception as exc:  # noqa: BLE001 - 前置检查需要打印直接原因
        return _status("database", False, f"{type(exc).__name__}: {exc}")
    finally:
        await engine.dispose()


async def main() -> int:
    backend_health_url = os.getenv("BACKEND_HEALTH_URL", "http://localhost:8000/health")
    frontend_url = os.getenv("FRONTEND_URL", "http://localhost:3000")

    results: list[bool] = []
    results.append(_status("docker", _command_exists("docker"), "docker CLI"))
    results.append(_status("postgres port", _tcp_open("127.0.0.1", 5432), "127.0.0.1:5432"))
    results.append(_status("redis port", _tcp_open("127.0.0.1", 6379), "127.0.0.1:6379"))
    backend_ok, backend_detail = _http_get(backend_health_url)
    results.append(_status("backend health", backend_ok, backend_detail))
    frontend_ok, frontend_detail = _http_get(frontend_url)
    results.append(_status("frontend", frontend_ok, frontend_detail[:80]))
    results.append(await _check_provider())
    results.append(await _check_db())
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
