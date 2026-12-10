import asyncio
import json
import uuid

import pytest

from app.services.chat_event_buffer import (
    ChatEventBuffer,
    InvalidLastEventId,
    StreamAccessDenied,
    StreamResumeUnavailable,
    parse_last_event_id,
)


class MemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.expirations: dict[str, int] = {}

    async def set(
        self,
        key: str,
        value: str,
        *,
        ex: int | None = None,
        nx: bool = False,
    ) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        if ex is not None:
            self.expirations[key] = ex
        return True

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def rpush(self, key: str, value: str) -> None:
        self.lists.setdefault(key, []).append(value)

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        values = self.lists.get(key, [])
        return values[start:] if end == -1 else values[start : end + 1]

    async def expire(self, key: str, seconds: int) -> bool:
        if key in self.values or key in self.lists:
            self.expirations[key] = seconds
            return True
        return False

    async def exists(self, key: str) -> int:
        return int(key in self.values or key in self.lists)


class FailingRedis:
    def __getattr__(self, name: str):
        async def unavailable(*args, **kwargs):
            raise ConnectionError("redis unavailable")

        return unavailable


def test_last_event_id_is_strict_and_round_trips() -> None:
    turn_id = uuid.uuid4()

    assert parse_last_event_id(f"{turn_id}:17") == (turn_id, 17)
    for value in ("", str(turn_id), f"{turn_id}:-1", "not-a-uuid:1"):
        with pytest.raises(InvalidLastEventId):
            parse_last_event_id(value)


@pytest.mark.asyncio
async def test_cross_instance_replay_preserves_sequence_and_identity() -> None:
    redis = MemoryRedis()
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    first_buffer = ChatEventBuffer(redis=redis, ttl_seconds=60, poll_seconds=0.01)

    async def source():
        yield {"type": "status", "stage": "retrieving"}
        yield {"type": "delta", "delta": "answer", "provisional": True}
        yield {"type": "done", "conversation_id": str(uuid.uuid4())}

    _, events = await first_buffer.start(
        user_id=user_id,
        workspace_id=workspace_id,
        demo_session_id=None,
        source_factory=lambda _turn_id: source(),
    )
    initial = [event async for event in events]

    assert [event["type"] for event in initial] == ["phase", "delta", "done"]
    assert [event["sequence"] for event in initial] == [1, 2, 3]
    assert len({event["turn_id"] for event in initial}) == 1
    assert all(
        event["event_id"] == f"{event['turn_id']}:{event['sequence']}"
        for event in initial
    )

    turn_id = uuid.UUID(initial[0]["turn_id"])
    second_buffer = ChatEventBuffer(redis=redis, ttl_seconds=60, poll_seconds=0.01)
    replay = [
        event
        async for event in second_buffer.subscribe(
            turn_id=turn_id,
            after_sequence=1,
            user_id=user_id,
            workspace_id=workspace_id,
            demo_session_id=None,
        )
    ]

    assert [event["sequence"] for event in replay] == [2, 3]
    metadata = json.loads(redis.values[f"chat:events:v1:{turn_id}:meta"])
    assert metadata["state"] == "completed"
    assert metadata["last_sequence"] == 3
    assert redis.expirations[f"chat:events:v1:{turn_id}"] == 60

    with pytest.raises(StreamAccessDenied):
        denied = second_buffer.subscribe(
            turn_id=turn_id,
            after_sequence=0,
            user_id=uuid.uuid4(),
            workspace_id=workspace_id,
            demo_session_id=None,
        )
        await anext(denied)

    await first_buffer.close()
    await second_buffer.close()


@pytest.mark.asyncio
async def test_redis_failure_keeps_local_stream_but_blocks_cross_worker_resume() -> None:
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    first_buffer = ChatEventBuffer(redis=FailingRedis(), ttl_seconds=60)

    async def source():
        yield {"type": "started"}
        yield {"type": "done"}

    _, events = await first_buffer.start(
        user_id=user_id,
        workspace_id=workspace_id,
        demo_session_id=None,
        source_factory=lambda _turn_id: source(),
    )
    initial = [event async for event in events]
    turn_id = uuid.UUID(initial[0]["turn_id"])
    local_replay = [
        event
        async for event in first_buffer.subscribe(
            turn_id=turn_id,
            after_sequence=1,
            user_id=user_id,
            workspace_id=workspace_id,
            demo_session_id=None,
        )
    ]
    assert [event["type"] for event in local_replay] == ["done"]

    second_buffer = ChatEventBuffer(redis=FailingRedis(), ttl_seconds=60)
    with pytest.raises(StreamResumeUnavailable):
        remote = second_buffer.subscribe(
            turn_id=turn_id,
            after_sequence=1,
            user_id=user_id,
            workspace_id=workspace_id,
            demo_session_id=None,
        )
        await anext(remote)

    await first_buffer.close()
    await second_buffer.close()


@pytest.mark.asyncio
async def test_cross_instance_cancel_stops_producer_and_emits_terminal_error() -> None:
    redis = MemoryRedis()
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    producer_closed = asyncio.Event()
    producer_buffer = ChatEventBuffer(redis=redis, ttl_seconds=60, poll_seconds=0.01)
    command_buffer = ChatEventBuffer(redis=redis, ttl_seconds=60, poll_seconds=0.01)

    async def source():
        try:
            yield {"type": "started"}
            await asyncio.Event().wait()
        finally:
            producer_closed.set()

    turn_id, events = await producer_buffer.start(
        user_id=user_id,
        workspace_id=workspace_id,
        demo_session_id=None,
        source_factory=lambda _turn_id: source(),
    )
    assert (await anext(events))["type"] == "started"
    assert await command_buffer.cancel(
        turn_id=turn_id,
        user_id=user_id,
        demo_session_id=None,
    ) == "cancelled"

    remaining = [event async for event in events]
    assert remaining[-1]["type"] == "error"
    assert remaining[-1]["code"] == "generation_cancelled"
    await asyncio.wait_for(producer_closed.wait(), timeout=1)

    await producer_buffer.close()
    await command_buffer.close()


@pytest.mark.asyncio
async def test_local_resume_after_failure_yields_error_event() -> None:
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    buffer = ChatEventBuffer(redis=MemoryRedis(), ttl_seconds=60, poll_seconds=0.01)

    async def source():
        yield {"type": "status", "stage": "retrieving"}
        yield {"type": "delta", "delta": "partial", "provisional": True}
        raise RuntimeError("provider exploded")

    _, events = await buffer.start(
        user_id=user_id,
        workspace_id=workspace_id,
        demo_session_id=None,
        source_factory=lambda _turn_id: source(),
    )
    initial = [event async for event in events]
    assert [event["type"] for event in initial] == ["phase", "delta", "error"]
    assert initial[-1]["code"] == "generation_failed"

    turn_id = uuid.UUID(initial[0]["turn_id"])
    replay = [
        event
        async for event in buffer.subscribe(
            turn_id=turn_id,
            after_sequence=2,
            user_id=user_id,
            workspace_id=workspace_id,
            demo_session_id=None,
        )
    ]
    assert [event["type"] for event in replay] == ["error"]
    assert replay[0]["code"] == "generation_failed"

    await buffer.close()


@pytest.mark.asyncio
async def test_cross_instance_resume_after_failure_yields_error_event() -> None:
    redis = MemoryRedis()
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    producer_buffer = ChatEventBuffer(redis=redis, ttl_seconds=60, poll_seconds=0.01)
    consumer_buffer = ChatEventBuffer(redis=redis, ttl_seconds=60, poll_seconds=0.01)

    async def source():
        yield {"type": "status", "stage": "retrieving"}
        yield {"type": "delta", "delta": "partial", "provisional": True}
        raise RuntimeError("provider exploded")

    _, events = await producer_buffer.start(
        user_id=user_id,
        workspace_id=workspace_id,
        demo_session_id=None,
        source_factory=lambda _turn_id: source(),
    )
    initial = [event async for event in events]
    assert initial[-1]["type"] == "error"
    assert initial[-1]["code"] == "generation_failed"

    turn_id = uuid.UUID(initial[0]["turn_id"])
    replay = [
        event
        async for event in consumer_buffer.subscribe(
            turn_id=turn_id,
            after_sequence=2,
            user_id=user_id,
            workspace_id=workspace_id,
            demo_session_id=None,
        )
    ]
    assert [event["type"] for event in replay] == ["error"]
    assert replay[0]["code"] == "generation_failed"

    metadata = json.loads(redis.values[f"chat:events:v1:{turn_id}:meta"])
    assert metadata["state"] == "failed"

    await producer_buffer.close()
    await consumer_buffer.close()


@pytest.mark.asyncio
async def test_idempotency_key_reuses_one_cross_instance_producer() -> None:
    redis = MemoryRedis()
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    producer_started = 0
    release = asyncio.Event()
    first_buffer = ChatEventBuffer(redis=redis, ttl_seconds=60, poll_seconds=0.01)
    second_buffer = ChatEventBuffer(redis=redis, ttl_seconds=60, poll_seconds=0.01)

    async def source():
        nonlocal producer_started
        producer_started += 1
        yield {"type": "started"}
        await release.wait()
        yield {"type": "done"}

    first_turn_id, first_events = await first_buffer.start(
        user_id=user_id,
        workspace_id=workspace_id,
        demo_session_id=None,
        source_factory=lambda _turn_id: source(),
        idempotency_key="logical-request-1",
    )
    second_turn_id, second_events = await second_buffer.start(
        user_id=user_id,
        workspace_id=workspace_id,
        demo_session_id=None,
        source_factory=lambda _turn_id: source(),
        idempotency_key="logical-request-1",
    )

    assert first_turn_id == second_turn_id
    assert (await anext(first_events))["type"] == "started"
    assert (await anext(second_events))["type"] == "started"
    assert producer_started == 1

    release.set()
    assert [event["type"] async for event in first_events] == ["done"]
    assert [event["type"] async for event in second_events] == ["done"]

    await first_buffer.close()
    await second_buffer.close()
