from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import settings
from app.models.chat_turn_lease import ChatTurnLease


class ChatTurnLeaseConflict(RuntimeError):
    code = "conversation_turn_in_progress"


class ChatTurnLeaseLost(RuntimeError):
    code = "conversation_turn_lease_lost"


@dataclass(frozen=True)
class ChatTurnLeaseHandle:
    conversation_id: uuid.UUID
    holder_id: uuid.UUID
    fencing_token: int
    expires_at: datetime


def _session_factory() -> Any:
    from app.db import SessionLocal

    return SessionLocal()


async def acquire_chat_turn_lease(
    conversation_id: uuid.UUID,
    *,
    holder_id: uuid.UUID | None = None,
    session_factory: Callable[[], Any] = _session_factory,
) -> ChatTurnLeaseHandle:
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=max(30, settings.chat_turn_lease_seconds))
    holder = holder_id or uuid.uuid4()
    statement = (
        pg_insert(ChatTurnLease)
        .values(
            conversation_id=conversation_id,
            holder_id=holder,
            fencing_token=1,
            expires_at=expires_at,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=[ChatTurnLease.conversation_id],
            set_={
                "holder_id": holder,
                "fencing_token": ChatTurnLease.fencing_token + 1,
                "expires_at": expires_at,
                "updated_at": now,
            },
            where=ChatTurnLease.expires_at <= now,
        )
        .returning(
            ChatTurnLease.conversation_id,
            ChatTurnLease.holder_id,
            ChatTurnLease.fencing_token,
            ChatTurnLease.expires_at,
        )
    )
    async with session_factory() as db:
        row = (await db.execute(statement)).first()
        await db.commit()
    if row is None:
        raise ChatTurnLeaseConflict("conversation already has an active turn")
    return ChatTurnLeaseHandle(
        conversation_id=row.conversation_id,
        holder_id=row.holder_id,
        fencing_token=int(row.fencing_token),
        expires_at=row.expires_at,
    )


async def renew_chat_turn_lease(
    handle: ChatTurnLeaseHandle,
    *,
    session_factory: Callable[[], Any] = _session_factory,
) -> ChatTurnLeaseHandle | None:
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=max(30, settings.chat_turn_lease_seconds))
    statement = (
        update(ChatTurnLease)
        .where(
            ChatTurnLease.conversation_id == handle.conversation_id,
            ChatTurnLease.holder_id == handle.holder_id,
            ChatTurnLease.fencing_token == handle.fencing_token,
            ChatTurnLease.expires_at > now,
        )
        .values(expires_at=expires_at, updated_at=now)
        .returning(ChatTurnLease.expires_at)
    )
    async with session_factory() as db:
        refreshed = (await db.execute(statement)).scalar_one_or_none()
        await db.commit()
    if refreshed is None:
        return None
    return ChatTurnLeaseHandle(
        conversation_id=handle.conversation_id,
        holder_id=handle.holder_id,
        fencing_token=handle.fencing_token,
        expires_at=refreshed,
    )


async def require_chat_turn_lease(
    db: AsyncSession,
    handle: ChatTurnLeaseHandle,
) -> None:
    """Fence a terminal write inside the caller's database transaction."""

    now = datetime.now(timezone.utc)
    owned = await db.scalar(
        select(ChatTurnLease.conversation_id)
        .where(
            ChatTurnLease.conversation_id == handle.conversation_id,
            ChatTurnLease.holder_id == handle.holder_id,
            ChatTurnLease.fencing_token == handle.fencing_token,
            ChatTurnLease.expires_at > now,
        )
        .with_for_update()
    )
    if owned is None:
        raise ChatTurnLeaseLost("chat turn lease expired or changed holder")


async def release_chat_turn_lease(
    handle: ChatTurnLeaseHandle,
    *,
    session_factory: Callable[[], Any] = _session_factory,
) -> None:
    # Keep the row so the next acquire increments the fencing token instead
    # of resetting it to 1 after every completed turn.
    statement = update(ChatTurnLease).where(
        ChatTurnLease.conversation_id == handle.conversation_id,
        ChatTurnLease.holder_id == handle.holder_id,
        ChatTurnLease.fencing_token == handle.fencing_token,
    ).values(expires_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc))
    async with session_factory() as db:
        await db.execute(statement)
        await db.commit()
