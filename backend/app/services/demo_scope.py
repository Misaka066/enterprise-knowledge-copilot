"""Canonical resource boundary for the shared Demo identity."""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.workspace import Workspace, WorkspaceMember


# The slug and primary filename are stable identifiers retained for existing
# Demo installations. User-visible names can evolve without orphaning the
# canonical read-only scope or leaving an obsolete VPN document searchable.
DEMO_WORKSPACE_NAME = "企业 IT 演示工作区"
DEMO_LEGACY_WORKSPACE_NAME = "VPN 演示工作区"
DEMO_KB_SLUG = "demo-vpn"
DEMO_KB_NAME = "企业 IT 自助知识库"
DEMO_DOCUMENT_NAME = "vpn-quick-guide.md"


@dataclass(frozen=True)
class DemoScope:
    workspace_id: uuid.UUID
    knowledge_base_id: uuid.UUID


async def resolve_demo_scope(db: AsyncSession, user_id: uuid.UUID) -> DemoScope | None:
    """Resolve the one read-only workspace/KB pair managed for a Demo user."""

    row = (
        await db.execute(
            select(Workspace.id, KnowledgeBase.id)
            .join(KnowledgeBase, KnowledgeBase.workspace_id == Workspace.id)
            .join(
                WorkspaceMember,
                (WorkspaceMember.workspace_id == Workspace.id)
                & (WorkspaceMember.user_id == user_id),
            )
            .join(
                Permission,
                (Permission.knowledge_base_id == KnowledgeBase.id)
                & (Permission.user_id == user_id),
            )
            .where(
                Workspace.owner_id == user_id,
                KnowledgeBase.slug == DEMO_KB_SLUG,
                KnowledgeBase.status == "active",
                Permission.level == "read",
            )
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    return DemoScope(workspace_id=row[0], knowledge_base_id=row[1])
