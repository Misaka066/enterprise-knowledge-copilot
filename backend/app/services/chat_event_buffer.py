"""Short-lived, resumable chat event streams backed by Redis."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from redis.asyncio import Redis

from app.config import settings


logger = logging.getLogger(__name__)
_TERMINAL_STATES = {"completed", "cancelled", "failed"}


class InvalidLastEventId(ValueError):
    code = "invalid_last_event_id"


class StreamResumeUnavailable(RuntimeError):
    code = "stream_resume_unavailable"


class StreamAccessDenied(PermissionError):
    code = "stream_resume_forbidden"


@dataclass
class _LocalTurn:
    turn_id: uuid.UUID
    user_id: uuid.UUID
    workspace_id: uuid.UUID
    demo_session_id: str | None
    events: list[dict[str, Any]] = field(default_factory=list)
    state: str = "active"
    failure: BaseException | None = None
    cancel_requested: bool = False
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    runner: asyncio.Task[None] | None = None
    watcher: asyncio.Task[None] | None = None
    cleanup: asyncio.Task[None] | None = None
    idempotency_cache_key: str | None = None


def parse_last_event_id(value: str) -> tuple[uuid.UUID, int]:
    candidate = value.strip()
    try:
        raw_turn_id, raw_sequence = candidate.rsplit(":", 1)
        turn_id = uuid.UUID(raw_turn_id)
        sequence = int(raw_sequence)
    except (ValueError, TypeError) as exc:
        raise InvalidLastEventId(candidate) from exc
    if sequence < 0 or candidate != f"{turn_id}:{sequence}":
        raise InvalidLastEventId(candidate)
    return turn_id, sequence


class ChatEventBuffer:
    def __init__(
        self,
        *,
        redis: Redis | None = None,
        ttl_seconds: int | None = None,
        poll_seconds: float | None = None,
    ) -> None:
        self._redis = redis
        self._owns_redis = redis is None
        self._ttl_seconds = max(
            30,
            int(ttl_seconds or settings.chat_event_buffer_ttl_seconds),
        )
        self._poll_seconds = max(
            0.05,
            float(poll_seconds or settings.chat_event_buffer_poll_seconds),
        )
        self._turns: dict[uuid.UUID, _LocalTurn] = {}
        self._idempotency_turns: dict[str, uuid.UUID] = {}
        self._start_lock = asyncio.Lock()

    def _client(self) -> Redis:
        if self._redis is None:
            self._redis = Redis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=0.5,
                socket_timeout=1.0,
            )
        return self._redis

    @staticmethod
    def _events_key(turn_id: uuid.UUID) -> str:
        return f"chat:events:v1:{turn_id}"

    @staticmethod
    def _meta_key(turn_id: uuid.UUID) -> str:
        return f"chat:events:v1:{turn_id}:meta"

    @staticmethod
    def _cancel_key(turn_id: uuid.UUID) -> str:
        return f"chat:events:v1:{turn_id}:cancel"

    @staticmethod
    def _idempotency_cache_key(
        *,
        idempotency_key: str,
        user_id: uuid.UUID,
        workspace_id: uuid.UUID,
        demo_session_id: str | None,
    ) -> str:
        identity = "\x1f".join(
            (
                str(user_id),
                str(workspace_id),
                demo_session_id or "",
                idempotency_key,
            )
        )
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return f"chat:events:v1:idempotency:{digest}"

    @staticmethod
    def _metadata(turn: _LocalTurn) -> dict[str, Any]:
        return {
            "turn_id": str(turn.turn_id),
            "user_id": str(turn.user_id),
            "workspace_id": str(turn.workspace_id),
            "demo_session_id": turn.demo_session_id,
            "state": turn.state,
            "last_sequence": len(turn.events),
        }

    async def _write_metadata(self, turn: _LocalTurn) -> bool:
        try:
            await self._client().set(
                self._meta_key(turn.turn_id),
                json.dumps(self._metadata(turn), ensure_ascii=True),
                ex=self._ttl_seconds,
            )
            return True
        except Exception as exc:
            logger.warning("Chat event metadata buffer unavailable: %s", type(exc).__name__)
            return False

    async def _append(self, turn: _LocalTurn, payload: dict[str, Any]) -> None:
        sequence = len(turn.events) + 1
        if payload.get("type") == "status":
            payload = {**payload, "type": "phase"}
        event = {
            **payload,
            "turn_id": str(turn.turn_id),
            "sequence": sequence,
            "event_id": f"{turn.turn_id}:{sequence}",
        }
        async with turn.condition:
            turn.events.append(event)
            turn.condition.notify_all()
        try:
            client = self._client()
            await client.rpush(
                self._events_key(turn.turn_id),
                json.dumps(event, ensure_ascii=False),
            )
            await client.expire(self._events_key(turn.turn_id), self._ttl_seconds)
            await self._write_metadata(turn)
        except Exception as exc:
            logger.warning("Chat event replay buffer unavailable: %s", type(exc).__name__)

    async def _finish(self, turn: _LocalTurn, state: str) -> None:
        async with turn.condition:
            turn.state = state
            turn.condition.notify_all()
        await self._write_metadata(turn)
        turn.cleanup = asyncio.create_task(self._cleanup_after_ttl(turn))

    async def _cleanup_after_ttl(self, turn: _LocalTurn) -> None:
        await asyncio.sleep(self._ttl_seconds)
        if self._turns.get(turn.turn_id) is turn:
            self._turns.pop(turn.turn_id, None)
        if (
            turn.idempotency_cache_key is not None
            and self._idempotency_turns.get(turn.idempotency_cache_key) == turn.turn_id
        ):
            self._idempotency_turns.pop(turn.idempotency_cache_key, None)

    async def _watch_cancel(self, turn: _LocalTurn) -> None:
        assert turn.runner is not None
        while not turn.runner.done():
            if turn.cancel_requested:
                turn.runner.cancel()
                return
            try:
                client = self._client()
                if await client.exists(self._cancel_key(turn.turn_id)):
                    turn.cancel_requested = True
                    turn.runner.cancel()
                    return
                await client.expire(self._events_key(turn.turn_id), self._ttl_seconds)
                await client.expire(self._meta_key(turn.turn_id), self._ttl_seconds)
                if turn.idempotency_cache_key is not None:
                    await client.expire(turn.idempotency_cache_key, self._ttl_seconds)
            except Exception:
                # Local streaming and same-process cancellation remain available.
                pass
            await asyncio.sleep(self._poll_seconds)

    async def _run(
        self,
        turn: _LocalTurn,
        source_factory: Callable[[uuid.UUID], AsyncIterator[dict[str, Any]]],
    ) -> None:
        source: AsyncIterator[dict[str, Any]] | None = None
        cancelled = False
        try:
            source = source_factory(turn.turn_id)
            async for event in source:
                await self._append(turn, event)
            cancelled = turn.cancel_requested
        except asyncio.CancelledError:
            cancelled = True
        except BaseException as exc:
            turn.failure = exc
            if turn.events:
                await self._append(
                    turn,
                    {
                        "type": "error",
                        "code": "generation_failed",
                        "message": "生成失败，请稍后重试或另起新对话。",
                    },
                )
            await self._finish(turn, "failed")
            return
        finally:
            if source is not None:
                closer = getattr(source, "aclose", None)
                if closer is not None:
                    try:
                        await closer()
                    except Exception as exc:
                        logger.warning(
                            "Chat event source cleanup failed: %s",
                            type(exc).__name__,
                        )
        if cancelled:
            await self._append(
                turn,
                {
                    "type": "error",
                    "code": "generation_cancelled",
                    "message": "本轮生成已取消，请查询会话获取最终状态。",
                },
            )
            await self._finish(turn, "cancelled")
            return
        await self._finish(turn, "completed")

    async def start(
        self,
        *,
        user_id: uuid.UUID,
        workspace_id: uuid.UUID,
        demo_session_id: str | None,
        source_factory: Callable[[uuid.UUID], AsyncIterator[dict[str, Any]]],
        idempotency_key: str | None = None,
    ) -> tuple[uuid.UUID, AsyncIterator[dict[str, Any]]]:
        normalized_idempotency_key = (idempotency_key or "").strip()
        cache_key = (
            self._idempotency_cache_key(
                idempotency_key=normalized_idempotency_key,
                user_id=user_id,
                workspace_id=workspace_id,
                demo_session_id=demo_session_id,
            )
            if normalized_idempotency_key
            else None
        )
        async with self._start_lock:
            if cache_key is not None:
                existing_local_id = self._idempotency_turns.get(cache_key)
                if existing_local_id in self._turns:
                    return existing_local_id, self.subscribe(
                        turn_id=existing_local_id,
                        after_sequence=0,
                        user_id=user_id,
                        workspace_id=workspace_id,
                        demo_session_id=demo_session_id,
                    )

            turn_id = uuid.uuid4()
            if cache_key is not None:
                try:
                    claimed = await self._client().set(
                        cache_key,
                        str(turn_id),
                        nx=True,
                        ex=self._ttl_seconds,
                    )
                except Exception as exc:
                    logger.warning(
                        "Chat idempotency registry unavailable: %s",
                        type(exc).__name__,
                    )
                else:
                    if not claimed:
                        try:
                            raw_existing_id = await self._client().get(cache_key)
                            existing_id = uuid.UUID(str(raw_existing_id))
                        except (ValueError, TypeError) as exc:
                            raise StreamResumeUnavailable(
                                normalized_idempotency_key
                            ) from exc
                        metadata = await self._wait_for_metadata(existing_id)
                        if metadata is None:
                            raise StreamResumeUnavailable(str(existing_id))
                        return existing_id, self.subscribe(
                            turn_id=existing_id,
                            after_sequence=0,
                            user_id=user_id,
                            workspace_id=workspace_id,
                            demo_session_id=demo_session_id,
                        )

            turn = _LocalTurn(
                turn_id=turn_id,
                user_id=user_id,
                workspace_id=workspace_id,
                demo_session_id=demo_session_id,
                idempotency_cache_key=cache_key,
            )
            self._turns[turn_id] = turn
            if cache_key is not None:
                self._idempotency_turns[cache_key] = turn_id
            await self._write_metadata(turn)
            turn.runner = asyncio.create_task(self._run(turn, source_factory))
            turn.watcher = asyncio.create_task(self._watch_cancel(turn))
            return turn_id, self.subscribe(
                turn_id=turn_id,
                after_sequence=0,
                user_id=user_id,
                workspace_id=workspace_id,
                demo_session_id=demo_session_id,
            )

    @staticmethod
    def _authorize(
        metadata: dict[str, Any],
        *,
        user_id: uuid.UUID,
        workspace_id: uuid.UUID | None,
        demo_session_id: str | None,
    ) -> None:
        if (
            metadata.get("user_id") != str(user_id)
            or (
                workspace_id is not None
                and metadata.get("workspace_id") != str(workspace_id)
            )
            or metadata.get("demo_session_id") != demo_session_id
        ):
            raise StreamAccessDenied(str(metadata.get("turn_id", "")))

    async def _redis_metadata(self, turn_id: uuid.UUID) -> dict[str, Any] | None:
        try:
            raw = await self._client().get(self._meta_key(turn_id))
        except Exception as exc:
            raise StreamResumeUnavailable(str(turn_id)) from exc
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise StreamResumeUnavailable(str(turn_id)) from exc
        return value if isinstance(value, dict) else None

    async def _wait_for_metadata(
        self,
        turn_id: uuid.UUID,
        *,
        timeout_seconds: float = 2.0,
    ) -> dict[str, Any] | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while True:
            metadata = await self._redis_metadata(turn_id)
            if metadata is not None or loop.time() >= deadline:
                return metadata
            await asyncio.sleep(self._poll_seconds)

    async def _local_events(
        self,
        turn: _LocalTurn,
        after_sequence: int,
    ) -> AsyncIterator[dict[str, Any]]:
        cursor = after_sequence
        while True:
            async with turn.condition:
                while len(turn.events) <= cursor and turn.state not in _TERMINAL_STATES:
                    await turn.condition.wait()
                pending = list(turn.events[cursor:])
                state = turn.state
                failure = turn.failure
            for event in pending:
                cursor = int(event["sequence"])
                yield event
            if state in _TERMINAL_STATES and cursor >= len(turn.events):
                if failure is not None and cursor == 0:
                    raise failure
                return

    async def _redis_events(
        self,
        turn_id: uuid.UUID,
        after_sequence: int,
    ) -> AsyncIterator[dict[str, Any]]:
        cursor = after_sequence
        while True:
            metadata = await self._redis_metadata(turn_id)
            if metadata is None:
                raise StreamResumeUnavailable(str(turn_id))
            try:
                raw_events = await self._client().lrange(
                    self._events_key(turn_id),
                    cursor,
                    -1,
                )
            except Exception as exc:
                raise StreamResumeUnavailable(str(turn_id)) from exc
            for raw in raw_events:
                try:
                    event = json.loads(raw)
                except (TypeError, json.JSONDecodeError) as exc:
                    raise StreamResumeUnavailable(str(turn_id)) from exc
                if not isinstance(event, dict):
                    raise StreamResumeUnavailable(str(turn_id))
                sequence = int(event.get("sequence", 0))
                if sequence <= cursor:
                    continue
                cursor = sequence
                yield event
            last_sequence = int(metadata.get("last_sequence", 0))
            if metadata.get("state") in _TERMINAL_STATES and cursor >= last_sequence:
                return
            await asyncio.sleep(self._poll_seconds)

    async def subscribe(
        self,
        *,
        turn_id: uuid.UUID,
        after_sequence: int,
        user_id: uuid.UUID,
        workspace_id: uuid.UUID | None,
        demo_session_id: str | None,
    ) -> AsyncIterator[dict[str, Any]]:
        turn = self._turns.get(turn_id)
        if turn is not None:
            self._authorize(
                self._metadata(turn),
                user_id=user_id,
                workspace_id=workspace_id,
                demo_session_id=demo_session_id,
            )
            async for event in self._local_events(turn, after_sequence):
                yield event
            return
        metadata = await self._redis_metadata(turn_id)
        if metadata is None:
            raise StreamResumeUnavailable(str(turn_id))
        self._authorize(
            metadata,
            user_id=user_id,
            workspace_id=workspace_id,
            demo_session_id=demo_session_id,
        )
        async for event in self._redis_events(turn_id, after_sequence):
            yield event

    async def cancel(
        self,
        *,
        turn_id: uuid.UUID,
        user_id: uuid.UUID,
        demo_session_id: str | None,
    ) -> str:
        turn = self._turns.get(turn_id)
        if turn is not None:
            self._authorize(
                self._metadata(turn),
                user_id=user_id,
                workspace_id=None,
                demo_session_id=demo_session_id,
            )
            if turn.state in _TERMINAL_STATES:
                return turn.state
            turn.cancel_requested = True
            if turn.runner is not None:
                turn.runner.cancel()
        else:
            metadata = await self._redis_metadata(turn_id)
            if metadata is None:
                raise StreamResumeUnavailable(str(turn_id))
            self._authorize(
                metadata,
                user_id=user_id,
                workspace_id=None,
                demo_session_id=demo_session_id,
            )
            if metadata.get("state") in _TERMINAL_STATES:
                return str(metadata["state"])
        try:
            await self._client().set(
                self._cancel_key(turn_id),
                "1",
                ex=self._ttl_seconds,
            )
        except Exception:
            if turn is None:
                raise StreamResumeUnavailable(str(turn_id))
        if turn is not None and turn.runner is not None:
            try:
                await asyncio.wait_for(asyncio.shield(turn.runner), timeout=5.0)
            except TimeoutError:
                return "cancel_requested"
            return turn.state

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5.0
        while loop.time() < deadline:
            metadata = await self._redis_metadata(turn_id)
            if metadata is None:
                raise StreamResumeUnavailable(str(turn_id))
            state = str(metadata.get("state", "active"))
            if state in _TERMINAL_STATES:
                return state
            await asyncio.sleep(self._poll_seconds)
        return "cancel_requested"

    async def close(self) -> None:
        turns = list(self._turns.values())
        for turn in turns:
            if turn.runner is not None and not turn.runner.done():
                turn.cancel_requested = True
                turn.runner.cancel()
        await asyncio.gather(
            *(turn.runner for turn in turns if turn.runner is not None),
            return_exceptions=True,
        )
        background_tasks: list[asyncio.Task[None]] = []
        for turn in turns:
            for task in (turn.watcher, turn.cleanup):
                if task is not None and not task.done():
                    task.cancel()
                    background_tasks.append(task)
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)
        self._turns.clear()
        self._idempotency_turns.clear()
        if self._owns_redis and self._redis is not None:
            await self._redis.aclose()
            self._redis = None


chat_event_buffer = ChatEventBuffer()
