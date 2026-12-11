"""Provision and expire the isolated Demo experience.

The Demo user is a normal user with a short-lived JWT sid. Only temporary data
created under that sid is deleted here; cost entries deliberately remain for
accounting and operational diagnosis.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any, Mapping

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import SessionLocal, engine
from app.models.agent import AgentRun
from app.models.conversation import Conversation
from app.models.document import Document, DocumentVersion
from app.models.ingest_job import IngestJob
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.user import User, UserPreference
from app.models.workspace import Workspace, WorkspaceAiPolicy, WorkspaceMember
from app.security import PasswordPolicyError, hash_password, validate_new_password
from app.services.demo_scope import (
    DEMO_DOCUMENT_NAME,
    DEMO_KB_NAME,
    DEMO_KB_SLUG,
    DEMO_LEGACY_WORKSPACE_NAME,
    DEMO_WORKSPACE_NAME,
)
from app.services.document_service import create_document_with_upload, reindex_document
from app.worker.queue import enqueue_ingest


logger = logging.getLogger(__name__)

DEMO_BOOTSTRAP_LOCK_ID = 0x52414744454D4F
_local_bootstrap_lock = asyncio.Lock()

DEMO_CORPUS_DIR = Path(__file__).resolve().parents[1] / "demo_corpus"
DEMO_CORPUS_FILES: tuple[tuple[str, str], ...] = (
    ("it-service-overview.md", "it-service-overview.md"),
    ("access-and-lifecycle.md", "access-and-lifecycle.md"),
    ("managed-laptops.md", "managed-laptops.md"),
    # Keep the stable database filename so the richer VPN guide replaces the
    # old quick guide instead of leaving contradictory chunks searchable.
    (DEMO_DOCUMENT_NAME, "vpn-and-remote-work.md"),
    ("incident-and-requests.md", "incident-and-requests.md"),
)


def load_demo_documents() -> tuple[tuple[str, bytes], ...]:
    """Load the curated, attributed enterprise IT corpus shipped with the app."""

    documents: list[tuple[str, bytes]] = []
    for filename, source_name in DEMO_CORPUS_FILES:
        source = DEMO_CORPUS_DIR / source_name
        data = source.read_bytes()
        if not data.strip():
            raise RuntimeError(f"demo_corpus_empty:{source_name}")
        documents.append((filename, data))
    return tuple(documents)


# Compatibility alias for callers that previously inspected the single seed.
DEMO_DOCUMENT = dict(load_demo_documents())[DEMO_DOCUMENT_NAME]


def demo_runtime_settings(base: Mapping[str, Any]) -> dict[str, Any]:
    """Return runtime settings for the isolated Demo experience.

    By default (``DEMO_USE_REAL_PROVIDER=false``), keep the seeded demo
    self-contained on deterministic local ``dev`` providers so offline/CI
    environments work without credentials. When ``DEMO_USE_REAL_PROVIDER=true``
    is explicitly configured, preserve the workspace's real primary/fallback
    LLM, embedding, and approved price quotes so Demo visitors experience real
    semantic retrieval and generation under the per-user daily budget guard.
    """
    runtime = dict(base)
    if settings.demo_use_real_provider:
        return runtime
    runtime.update(
        {
            "llm_provider": "dev",
            "llm_model": "dev-llm",
            "llm_base_url": "",
            "llm_api_key": "",
            "llm_connection_id": None,
            "provider_connection_id": None,
            "router_provider": "",
            "router_base_url": "",
            "router_api_key": "",
            "router_model": "",
            "embedding_provider": "dev",
            "embedding_model": "dev-embedding",
            "embedding_base_url": "",
            "embedding_api_key": "",
            "embedding_connection_id": None,
            "rerank_provider": "none",
            "rerank_connection_id": None,
            "vision_provider": "dev",
            "vision_connection_id": None,
            "ocr_provider": "dev",
            "ocr_connection_id": None,
        }
    )
    # A real-provider fallback must never leak into a simulated Demo request.
    runtime.pop("llm_fallback", None)
    runtime.pop("llm_fallbacks", None)
    runtime.pop("rerank_fallbacks", None)
    runtime.pop("approved_price_quotes", None)
    return runtime


def is_demo_knowledge_base(knowledge_base: KnowledgeBase | None) -> bool:
    """REV-105: 双重校验 slug + name，避免任一标志被单独篡改即绕过保护。

    slug 是查找 demo KB 的主键；name 作为纵深——运维误改 slug 或单独改 name
    都不会让保护失效，二者须同时匹配 bootstrap 写入的固定值。
    """
    return bool(
        knowledge_base is not None
        and knowledge_base.slug == DEMO_KB_SLUG
        and knowledge_base.name == DEMO_KB_NAME
    )


def configured_demo_email() -> str | None:
    """Return a response-schema-safe Demo email without checking DNS."""
    try:
        return validate_email(settings.demo_email.strip(), check_deliverability=False).normalized
    except EmailNotValidError:
        logger.warning("DEMO_EMAIL is not a valid email address")
        return None


async def cleanup_expired_demo_data(db: AsyncSession) -> dict[str, int]:
    """Delete sid-bound data after expiry while preserving the cost ledger."""
    now = datetime.now(timezone.utc)
    expired_preference = await db.execute(
        delete(UserPreference).where(
            UserPreference.session_id != "",
            UserPreference.expires_at.is_not(None),
            UserPreference.expires_at <= now,
        )
    )
    # Remove runs first so any SET NULL relation is settled before conversation
    # cascades remove messages and their feedback.
    expired_runs = await db.execute(
        delete(AgentRun).where(
            AgentRun.demo_session_id.is_not(None),
            AgentRun.expires_at.is_not(None),
            AgentRun.expires_at <= now,
        )
    )
    expired_conversations = await db.execute(
        delete(Conversation).where(
            Conversation.demo_session_id.is_not(None),
            Conversation.expires_at.is_not(None),
            Conversation.expires_at <= now,
        )
    )
    await db.commit()
    return {
        "preferences": int(expired_preference.rowcount or 0),
        "agent_runs": int(expired_runs.rowcount or 0),
        "conversations": int(expired_conversations.rowcount or 0),
    }


@asynccontextmanager
async def _demo_bootstrap_lock():
    """Serialize the full bootstrap even though it commits in multiple stages."""

    started = perf_counter()
    if engine.dialect.name != "postgresql":
        async with _local_bootstrap_lock:
            logger.info("Demo bootstrap lock acquired after %.3fs", perf_counter() - started)
            yield
        return

    async with engine.connect() as lock_connection:
        await lock_connection.execute(
            text("SELECT pg_advisory_lock(:lock_id)"),
            {"lock_id": DEMO_BOOTSTRAP_LOCK_ID},
        )
        logger.info("Demo bootstrap lock acquired after %.3fs", perf_counter() - started)
        try:
            yield
        finally:
            await lock_connection.execute(
                text("SELECT pg_advisory_unlock(:lock_id)"),
                {"lock_id": DEMO_BOOTSTRAP_LOCK_ID},
            )


async def _ensure_demo_document(
    db: AsyncSession,
    *,
    knowledge_base_id: uuid.UUID,
    actor_id: uuid.UUID,
    filename: str,
    data: bytes,
    force_reindex: bool = False,
) -> None:
    """Create or recover one checksum-addressed document in the Demo corpus."""

    checksum = hashlib.sha256(data).hexdigest()
    existing = await db.scalar(
        select(DocumentVersion)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(
            Document.knowledge_base_id == knowledge_base_id,
            Document.filename == filename,
            DocumentVersion.file_hash == checksum,
        )
        .order_by(DocumentVersion.version_no.desc())
        .limit(1)
    )
    if existing is None:
        await create_document_with_upload(
            db,
            knowledge_base_id,
            filename,
            "text/markdown",
            data,
            actor_id=actor_id,
        )
        return

    document = await db.get(Document, existing.document_id)
    if force_reindex and document is not None and document.current_version_id is not None:
        try:
            await reindex_document(db, document, actor_id=actor_id)
        except Exception as exc:  # noqa: BLE001 - best-effort reindex during provider mode switch
            logger.warning(
                "Failed to enqueue demo reindex for %s: %s",
                filename,
                exc,
            )
        return
    retry_query = (
        select(IngestJob)
        .where(IngestJob.document_version_id == existing.id)
        .order_by(IngestJob.created_at.desc())
        .limit(1)
    )
    if isinstance(db, AsyncSession):
        retry_query = retry_query.with_for_update()
    retry_job = await db.scalar(retry_query)
    # A failed update may still have an older current version. Retry the exact
    # desired version instead of considering the presence of old chunks a
    # successful bootstrap. ``force=True`` also recovers jobs lost with Redis.
    if retry_job is None or retry_job.status not in {"failed", "pending"}:
        return
    # A pending row with started_at set is a committed recovery lease. Another
    # bootstrap must not enqueue a second generation while the first is in flight.
    if retry_job.status == "pending" and retry_job.started_at is not None:
        return
    previous_status = retry_job.status
    next_attempt = max(1, int(retry_job.attempts or 0) + (1 if previous_status == "failed" else 0))
    lease_started_at = datetime.now(timezone.utc)
    retry_job.status = "pending"
    retry_job.progress = 0
    retry_job.retryable = True
    # attempts is never rewound: it feeds the provider call identity, and
    # resetting it would re-derive an already charged provider call key.
    retry_job.attempts = next_attempt
    retry_job.started_at = lease_started_at
    retry_job.finished_at = None
    retry_job.initiating_user_id = actor_id
    retry_job.allow_user_budget_overdraft = False
    if document is not None and document.current_version_id is None:
        document.status = "pending"
    await db.commit()
    try:
        await enqueue_ingest(
            str(retry_job.id),
            force=True,
            force_recovery=True,
            force_recovery_attempt=next_attempt,
        )
    except Exception as exc:  # noqa: BLE001 - converge the committed recovery lease
        async with SessionLocal() as recovery_db:
            locked = await recovery_db.get(IngestJob, retry_job.id, with_for_update=True)
            if (
                locked is not None
                and locked.status == "pending"
                and int(locked.attempts or 0) == next_attempt
                and locked.started_at == lease_started_at
            ):
                locked.status = "failed"
                locked.retryable = True
                if locked.error is None:
                    locked.error = f"demo recovery enqueue failed: {exc}"[:2000]
                locked.started_at = None
                locked.finished_at = datetime.now(timezone.utc)
                await recovery_db.commit()
            else:
                await recovery_db.rollback()
        raise


async def bootstrap_demo_data(db: AsyncSession) -> dict[str, str] | None:
    """Create one stable read-only VPN demo data set when explicitly enabled."""
    if not settings.demo_bootstrap_enabled:
        return None
    async with _demo_bootstrap_lock():
        return await _bootstrap_demo_data_locked(db)


async def _bootstrap_demo_data_locked(db: AsyncSession) -> dict[str, str] | None:
    """Reconcile Demo data while the process-independent lock is held."""

    email = configured_demo_email()
    if email is None:
        return None
    password = settings.demo_password.strip()
    if not password:
        logger.warning("DEMO_BOOTSTRAP_ENABLED is set but DEMO_PASSWORD is empty")
        return None
    try:
        validate_new_password(password)
    except PasswordPolicyError:
        logger.warning("DEMO_PASSWORD does not meet the configured password policy")
        return None

    demo_user = await db.scalar(select(User).where(User.email == email))
    if demo_user is None:
        # Preserve the one stable demo identity when an earlier local setup
        # used an address that is invalid under the API response schema.
        demo_user = await db.scalar(
            select(User)
            .join(Workspace, Workspace.owner_id == User.id)
            .join(KnowledgeBase, KnowledgeBase.workspace_id == Workspace.id)
            .where(
                User.is_demo.is_(True),
                KnowledgeBase.slug == DEMO_KB_SLUG,
            )
            .order_by(User.created_at.asc())
            .limit(1)
        )
        if demo_user is None:
            demo_user = User(
                email=email,
                display_name="Demo User",
                hashed_password=hash_password(password),
                role="user",
                is_demo=True,
                is_active=True,
            )
            db.add(demo_user)
            await db.flush()
        else:
            demo_user.email = email
    elif not demo_user.is_demo:
        logger.error("DEMO_EMAIL belongs to a non-demo user; bootstrap is skipped")
        await db.rollback()
        return None

    knowledge_base = await db.scalar(
        select(KnowledgeBase).where(KnowledgeBase.slug == DEMO_KB_SLUG)
    )
    if knowledge_base is not None:
        workspace = await db.get(Workspace, knowledge_base.workspace_id)
        if workspace is None or workspace.owner_id != demo_user.id:
            raise RuntimeError("demo_knowledge_base_slug_conflict")
    else:
        workspace = await db.scalar(
            select(Workspace).where(
                Workspace.owner_id == demo_user.id,
                Workspace.name.in_(
                    (DEMO_WORKSPACE_NAME, DEMO_LEGACY_WORKSPACE_NAME)
                ),
            )
        )
        if workspace is None:
            workspace = Workspace(
                name=DEMO_WORKSPACE_NAME,
                owner_id=demo_user.id,
                workspace_type="team",
            )
            db.add(workspace)
            await db.flush()
    workspace.name = DEMO_WORKSPACE_NAME
    member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace.id,
            WorkspaceMember.user_id == demo_user.id,
        )
    )
    if member is None:
        db.add(WorkspaceMember(workspace_id=workspace.id, user_id=demo_user.id, role="viewer"))
    policy = await db.scalar(
        select(WorkspaceAiPolicy).where(WorkspaceAiPolicy.workspace_id == workspace.id)
    )
    if policy is None:
        db.add(WorkspaceAiPolicy(workspace_id=workspace.id))

    target_embedding_model = (
        settings.embedding_model if settings.demo_use_real_provider else "dev-embedding"
    )
    embedding_model_changed = False
    if knowledge_base is None:
        knowledge_base = KnowledgeBase(
            workspace_id=workspace.id,
            slug=DEMO_KB_SLUG,
            name=DEMO_KB_NAME,
            description="基于公开企业实践改编的只读 IT 自助服务资料，用于产品演示。",
            embedding_model=target_embedding_model,
            status="active",
        )
        db.add(knowledge_base)
        await db.flush()
    else:
        # Keep the seeded KB metadata aligned with the active Demo provider mode.
        # Switching between dev-embedding and a real embedding model triggers an
        # idempotent reindex of the seeded corpus below.
        embedding_model_changed = knowledge_base.embedding_model != target_embedding_model
        knowledge_base.name = DEMO_KB_NAME
        knowledge_base.description = (
            "基于公开企业实践改编的只读 IT 自助服务资料，用于产品演示。"
        )
        knowledge_base.embedding_model = target_embedding_model
        knowledge_base.status = "active"
    permission = await db.scalar(
        select(Permission).where(
            Permission.user_id == demo_user.id,
            Permission.knowledge_base_id == knowledge_base.id,
        )
    )
    if permission is None:
        db.add(Permission(user_id=demo_user.id, knowledge_base_id=knowledge_base.id, level="read"))
    elif permission.level != "read":
        permission.level = "read"
    removed_permissions = await db.execute(
        delete(Permission).where(
            Permission.user_id == demo_user.id,
            Permission.knowledge_base_id != knowledge_base.id,
            Permission.level != "owner",
        )
    )
    removed_memberships = await db.execute(
        delete(WorkspaceMember).where(
            WorkspaceMember.user_id == demo_user.id,
            WorkspaceMember.workspace_id != workspace.id,
            WorkspaceMember.workspace_id.in_(
                select(Workspace.id).where(Workspace.owner_id != demo_user.id)
            ),
        )
    )
    cleaned_permissions = int(removed_permissions.rowcount or 0)
    cleaned_memberships = int(removed_memberships.rowcount or 0)
    if cleaned_permissions or cleaned_memberships:
        logger.warning(
            "Removed non-canonical Demo access: permissions=%d memberships=%d",
            cleaned_permissions,
            cleaned_memberships,
        )
    await db.commit()

    for filename, data in load_demo_documents():
        await _ensure_demo_document(
            db,
            knowledge_base_id=knowledge_base.id,
            actor_id=demo_user.id,
            filename=filename,
            data=data,
            force_reindex=embedding_model_changed,
        )
    return {
        "user_id": str(demo_user.id),
        "workspace_id": str(workspace.id),
        "knowledge_base_id": str(knowledge_base.id),
    }
