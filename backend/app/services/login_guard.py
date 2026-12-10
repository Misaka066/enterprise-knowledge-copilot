"""Distributed login throttling with a small local fallback for development."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass

from redis.asyncio import Redis

from app.config import settings


logger = logging.getLogger(__name__)


@dataclass
class _LocalFailure:
    count: int
    window_until: float
    blocked_until: float = 0.0


_local: dict[str, _LocalFailure] = {}
_local_lock = asyncio.Lock()


def _key(kind: str, value: str) -> str:
    digest = hashlib.sha256(value.strip().casefold().encode("utf-8")).hexdigest()
    return f"auth:login:{kind}:{digest}"


def _retry_seconds(count: int) -> int:
    return min(settings.login_lock_seconds, max(1, 2 ** max(0, count - 1)))


async def _redis() -> Redis | None:
    if settings.debug:
        return None
    return Redis.from_url(settings.redis_url, decode_responses=True)


async def _local_check(keys: tuple[str, ...]) -> int:
    now = time.monotonic()
    async with _local_lock:
        retry = 0
        for key in keys:
            state = _local.get(key)
            if state is None or state.window_until <= now:
                _local.pop(key, None)
                continue
            remaining = state.blocked_until - now
            if remaining > 0:
                # ceil so a 1s lock never collapses to 0 via int truncation
                retry = max(retry, max(1, int(remaining + 0.999)))
        return retry


async def _local_record(keys_and_limits: tuple[tuple[str, int], ...]) -> int:
    now = time.monotonic()
    async with _local_lock:
        retry = 0
        for key, limit in keys_and_limits:
            state = _local.get(key)
            if state is None or state.window_until <= now:
                state = _LocalFailure(
                    count=0,
                    window_until=now + settings.login_rate_window_seconds,
                )
                _local[key] = state
            state.count += 1
            if state.count >= limit:
                delay = _retry_seconds(state.count - limit + 1)
                state.blocked_until = max(state.blocked_until, now + delay)
                retry = max(retry, delay)
        return retry


async def _local_clear(key: str) -> None:
    async with _local_lock:
        _local.pop(key, None)


async def check_login_allowed(*, email: str, client_ip: str) -> int:
    """Return retry-after seconds, or zero when the attempt may proceed."""

    keys = (_key("account", email), _key("ip", client_ip or "unknown"))
    redis = await _redis()
    if redis is not None:
        try:
            try:
                ttls = [max(0, int(await redis.ttl(f"{key}:blocked"))) for key in keys]
                return max(ttls, default=0)
            except Exception as exc:
                logger.warning(
                    "Login rate-limit Redis unavailable during check: %s",
                    type(exc).__name__,
                )
                return await _local_check(keys)
        finally:
            await redis.aclose()

    return await _local_check(keys)


async def record_login_failure(*, email: str, client_ip: str) -> int:
    keys_and_limits = (
        (_key("account", email), settings.login_rate_account_limit),
        (_key("ip", client_ip or "unknown"), settings.login_rate_ip_limit),
    )
    redis = await _redis()
    if redis is not None:
        try:
            try:
                retry = 0
                for key, limit in keys_and_limits:
                    count = int(await redis.incr(key))
                    await redis.expire(key, settings.login_rate_window_seconds)
                    if count >= limit:
                        block_key = f"{key}:blocked"
                        delay = _retry_seconds(count - limit + 1)
                        await redis.set(block_key, "1", ex=delay)
                        retry = max(retry, delay)
                return retry
            except Exception as exc:
                logger.warning(
                    "Login rate-limit Redis unavailable during failure record: %s",
                    type(exc).__name__,
                )
                return await _local_record(keys_and_limits)
        finally:
            await redis.aclose()

    return await _local_record(keys_and_limits)


async def record_login_success(*, email: str) -> None:
    key = _key("account", email)
    redis = await _redis()
    if redis is not None:
        try:
            try:
                await redis.delete(key, f"{key}:blocked")
            except Exception as exc:
                logger.warning(
                    "Login rate-limit Redis unavailable during success clear: %s",
                    type(exc).__name__,
                )
                await _local_clear(key)
            return
        finally:
            await redis.aclose()
    await _local_clear(key)
