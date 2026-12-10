"""Which corporate contact details a knowledge base keeps verbatim (Q-01).

The platform default (``app_settings.global.redaction_allowlist``) and the
knowledge base's own list are merged; neither can remove an entry the other
adds. Anything that cannot be loaded falls back to the empty allowlist, which
redacts more, never less.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.redaction import EMPTY_ALLOWLIST, RedactionAllowlist
from app.models.setting import AppSetting
from app.models.knowledge_base import KnowledgeBase

GLOBAL_SETTINGS_KEY = "global"


async def redaction_allowlist_for(
    db: Any,
    knowledge_base_id: uuid.UUID | None,
    *,
    runtime_settings: Mapping[str, Any] | None = None,
) -> RedactionAllowlist:
    if not isinstance(db, AsyncSession):
        # Unit-test doubles carry no allowlist; redacting everything is the safe side.
        if runtime_settings is None:
            return EMPTY_ALLOWLIST
        return RedactionAllowlist.from_mappings(runtime_settings.get("redaction_allowlist"))
    if runtime_settings is not None:
        platform = runtime_settings.get("redaction_allowlist")
    else:
        stored = await db.scalar(select(AppSetting.value).where(AppSetting.key == GLOBAL_SETTINGS_KEY))
        platform = (stored or {}).get("redaction_allowlist") if isinstance(stored, dict) else None
    own = None
    if knowledge_base_id is not None:
        own = await db.scalar(
            select(KnowledgeBase.redaction_allowlist).where(KnowledgeBase.id == knowledge_base_id)
        )
    return RedactionAllowlist.from_mappings(platform, own)
