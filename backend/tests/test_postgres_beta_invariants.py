"""Real PostgreSQL concurrency gates for the controlled Beta.

The suite is opt-in because it requires a migrated, disposable test database.
CI sets ``TEST_POSTGRES_DATABASE_URL`` to a database whose name contains ``test``.
"""

from __future__ import annotations

import asyncio
import os
import unittest
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.knowledge_bases import revoke_permission
from app.api.v1.users import deactivate_user
from app.models.conversation import Conversation, Message
from app.models.document import Document
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.model_cost import ModelCostBucket, ModelCostEntry
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.observability.budget import (
    ModelBudgetExceededError,
    ProviderCallIdentityConflict,
    reserve_model_cost,
    shanghai_budget_date,
)
from app.services.chat_service import save_cancelled_assistant_message
from app.services.chat_turn_lease import (
    ChatTurnLeaseConflict,
    acquire_chat_turn_lease,
    release_chat_turn_lease,
)


DATABASE_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "")


@unittest.skipUnless(DATABASE_URL, "TEST_POSTGRES_DATABASE_URL is not configured")
class PostgresBetaInvariantTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        database_name = DATABASE_URL.rsplit("/", 1)[-1].split("?", 1)[0]
        if "test" not in database_name.casefold():
            self.skipTest("concurrency gate requires a disposable test database")
        self.engine = create_async_engine(DATABASE_URL, pool_size=8, max_overflow=0)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def _create_users(self, count: int, *, role: str = "user") -> list[User]:
        users = [
            User(
                email=f"pg-beta-{uuid.uuid4()}@example.com",
                hashed_password="not-used",
                display_name=f"User {index}",
                role=role,
                is_active=True,
            )
            for index in range(count)
        ]
        async with self.sessions() as db:
            db.add_all(users)
            await db.commit()
        return users

    async def _create_workspace(self, owner: User) -> Workspace:
        workspace = Workspace(
            name=f"PG Beta {uuid.uuid4()}",
            owner_id=owner.id,
            workspace_type="team",
        )
        async with self.sessions() as db:
            db.add(workspace)
            await db.commit()
        return workspace

    async def test_concurrent_admin_deactivation_preserves_one_active_admin(self) -> None:
        first, second = await self._create_users(2, role="admin")

        async def deactivate(actor_id: uuid.UUID, target_id: uuid.UUID):
            async with self.sessions() as db:
                actor = await db.get(User, actor_id)
                assert actor is not None
                try:
                    await deactivate_user(target_id, user=actor, db=db)
                    return "deactivated"
                except HTTPException as exc:
                    await db.rollback()
                    return exc

        results = await asyncio.gather(
            deactivate(first.id, second.id),
            deactivate(second.id, first.id),
        )

        self.assertEqual(1, results.count("deactivated"))
        async with self.sessions() as db:
            active = await db.scalar(
                select(func.count(User.id)).where(
                    User.id.in_([first.id, second.id]),
                    User.role == "admin",
                    User.is_active.is_(True),
                )
            )
        self.assertEqual(1, active)

    async def test_concurrent_owner_revocation_preserves_one_kb_owner(self) -> None:
        first, second = await self._create_users(2)
        workspace = await self._create_workspace(first)
        kb = KnowledgeBase(
            workspace_id=workspace.id,
            name=f"KB {uuid.uuid4()}",
            description="",
            embedding_model="dev",
            status="active",
        )
        async with self.sessions() as db:
            db.add_all(
                [
                    WorkspaceMember(
                        workspace_id=workspace.id, user_id=first.id, role="owner"
                    ),
                    WorkspaceMember(
                        workspace_id=workspace.id, user_id=second.id, role="admin"
                    ),
                    kb,
                ]
            )
            await db.flush()
            db.add_all(
                [
                    Permission(
                        user_id=first.id,
                        knowledge_base_id=kb.id,
                        level="owner",
                        can_consume_ai=True,
                    ),
                    Permission(
                        user_id=second.id,
                        knowledge_base_id=kb.id,
                        level="owner",
                        can_consume_ai=True,
                    ),
                ]
            )
            await db.commit()

        async def revoke(actor_id: uuid.UUID, target_id: uuid.UUID):
            async with self.sessions() as db:
                actor = await db.get(User, actor_id)
                assert actor is not None
                try:
                    await revoke_permission(kb.id, target_id, user=actor, db=db)
                    return "revoked"
                except HTTPException as exc:
                    await db.rollback()
                    return exc

        results = await asyncio.gather(
            revoke(first.id, second.id),
            revoke(second.id, first.id),
        )

        self.assertEqual(1, results.count("revoked"))
        async with self.sessions() as db:
            owners = await db.scalar(
                select(func.count(Permission.id)).where(
                    Permission.knowledge_base_id == kb.id,
                    Permission.level == "owner",
                )
            )
        self.assertEqual(1, owners)

    async def test_database_rejects_two_workspace_owners(self) -> None:
        first, second = await self._create_users(2)
        workspace = await self._create_workspace(first)

        async def insert_owner(user_id: uuid.UUID):
            async with self.sessions() as db:
                db.add(
                    WorkspaceMember(
                        workspace_id=workspace.id,
                        user_id=user_id,
                        role="owner",
                    )
                )
                try:
                    await db.commit()
                    return "inserted"
                except IntegrityError as exc:
                    await db.rollback()
                    return exc

        results = await asyncio.gather(insert_owner(first.id), insert_owner(second.id))

        self.assertEqual(1, results.count("inserted"))
        self.assertEqual(1, sum(isinstance(item, IntegrityError) for item in results))

    async def test_concurrent_turn_acquire_has_one_active_holder(self) -> None:
        user = (await self._create_users(1))[0]
        workspace = await self._create_workspace(user)
        conversation = Conversation(
            workspace_id=workspace.id,
            user_id=user.id,
            title="lease",
        )
        async with self.sessions() as db:
            db.add(conversation)
            await db.commit()

        async def acquire(holder_id: uuid.UUID):
            try:
                return await acquire_chat_turn_lease(
                    conversation.id,
                    holder_id=holder_id,
                    session_factory=self.sessions,
                )
            except ChatTurnLeaseConflict as exc:
                return exc

        results = await asyncio.gather(acquire(uuid.uuid4()), acquire(uuid.uuid4()))

        self.assertEqual(
            1, sum(isinstance(item, ChatTurnLeaseConflict) for item in results)
        )
        self.assertEqual(1, sum(not isinstance(item, Exception) for item in results))

    async def test_same_filename_insert_has_one_deterministic_winner(self) -> None:
        user = (await self._create_users(1))[0]
        workspace = await self._create_workspace(user)
        kb = KnowledgeBase(
            workspace_id=workspace.id,
            name=f"KB {uuid.uuid4()}",
            description="",
            embedding_model="dev",
            status="active",
        )
        async with self.sessions() as db:
            db.add(kb)
            await db.commit()

        async def insert_document():
            async with self.sessions() as db:
                db.add(
                    Document(
                        knowledge_base_id=kb.id,
                        filename="same-name.pdf",
                        mime_type="application/pdf",
                        status="pending",
                    )
                )
                try:
                    await db.commit()
                    return "inserted"
                except IntegrityError as exc:
                    await db.rollback()
                    return exc

        results = await asyncio.gather(insert_document(), insert_document())

        self.assertEqual(1, results.count("inserted"))
        self.assertEqual(1, sum(isinstance(item, IntegrityError) for item in results))

    async def test_concurrent_budget_reservations_cannot_exceed_limit(self) -> None:
        runtime_settings = {
            "max_daily_model_cost": 1.0,
            "llm_pricing_mode": "custom",
            "llm_input_cost_per_million": 1.0,
            "llm_output_cost_per_million": 1.0,
        }
        async def reserve():
            try:
                return await reserve_model_cost(
                    runtime_settings=runtime_settings,
                    purpose="chat",
                    provider="openai",
                    model="pg-beta-model",
                    payload={"messages": []},
                    max_output_tokens=600_000,
                    request_id=str(uuid.uuid4()),
                    idempotency_key=str(uuid.uuid4()),
                    now=datetime.now(timezone.utc),
                    session_factory=self.sessions,
                )
            except ModelBudgetExceededError as exc:
                return exc

        results = await asyncio.gather(reserve(), reserve())

        self.assertEqual(
            1, sum(isinstance(item, ModelBudgetExceededError) for item in results)
        )
        self.assertEqual(1, sum(not isinstance(item, Exception) for item in results))

    async def test_concurrent_identical_provider_reservations_increment_once(self) -> None:
        provider_call_id = uuid.uuid4()
        reservation_id = uuid.uuid4()
        runtime_settings = {
            "max_daily_model_cost": 10.0,
            "llm_pricing_mode": "custom",
            "llm_input_cost_per_million": 1.0,
            "llm_output_cost_per_million": 1.0,
        }
        budget_date = shanghai_budget_date()
        async with self.sessions() as db:
            existing_bucket = await db.get(ModelCostBucket, budget_date)
            reserved_before = (
                Decimal(existing_bucket.reserved_cost)
                if existing_bucket is not None
                else Decimal("0")
            )

        async def reserve():
            return await reserve_model_cost(
                runtime_settings=runtime_settings,
                purpose="chat",
                provider="openai",
                model="pg-idempotent-model",
                payload={"messages": [{"role": "user", "content": "same"}]},
                max_output_tokens=100,
                provider_call_id=provider_call_id,
                reservation_id=reservation_id,
                session_factory=self.sessions,
            )

        first, second = await asyncio.gather(reserve(), reserve())
        self.assertEqual(first.entry_id, second.entry_id)
        self.assertTrue(first.replayed or second.replayed)

        async with self.sessions() as db:
            entries = await db.scalar(
                select(func.count())
                .select_from(ModelCostEntry)
                .where(ModelCostEntry.provider_call_id == provider_call_id)
            )
            bucket = await db.get(ModelCostBucket, first.budget_date)
        self.assertEqual(1, entries)
        self.assertIsNotNone(bucket)
        self.assertEqual(first.reserved_cost, Decimal(bucket.reserved_cost) - reserved_before)

        with self.assertRaises(ProviderCallIdentityConflict):
            await reserve_model_cost(
                runtime_settings=runtime_settings,
                purpose="chat",
                provider="openai",
                model="pg-idempotent-model",
                payload={"messages": [{"role": "user", "content": "same"}]},
                max_output_tokens=100,
                provider_call_id=provider_call_id,
                reservation_id=uuid.uuid4(),
                session_factory=self.sessions,
            )

    async def test_stale_worker_cannot_persist_cancelled_terminal_after_lease_takeover(
        self,
    ) -> None:
        owner = (await self._create_users(1))[0]
        workspace = await self._create_workspace(owner)
        conversation = Conversation(
            workspace_id=workspace.id,
            user_id=owner.id,
            title="lease takeover",
        )
        user_message = Message(
            conversation_id=conversation.id,
            role="user",
            content="question",
        )
        async with self.sessions() as db:
            db.add(conversation)
            await db.flush()
            user_message.conversation_id = conversation.id
            db.add(user_message)
            await db.commit()

        stale = await acquire_chat_turn_lease(
            conversation.id, session_factory=self.sessions
        )
        await release_chat_turn_lease(stale, session_factory=self.sessions)
        current = await acquire_chat_turn_lease(
            conversation.id, session_factory=self.sessions
        )
        try:
            with patch(
                "app.services.chat_service.SessionLocal",
                self.sessions,
            ):
                message_id = await save_cancelled_assistant_message(
                    conversation.id,
                    user_message.id,
                    lease_handle=stale,
                )
            self.assertIsNone(message_id)
            async with self.sessions() as db:
                assistant_count = await db.scalar(
                    select(func.count())
                    .select_from(Message)
                    .where(
                        Message.conversation_id == conversation.id,
                        Message.role == "assistant",
                    )
                )
            self.assertEqual(0, assistant_count)
        finally:
            await release_chat_turn_lease(current, session_factory=self.sessions)
