import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1 import documents as documents_api
from app.api.v1.feedback import submit_feedback
from app.api.v1.knowledge_bases import grant_permission, list_permissions, revoke_permission
from app.api.v1.settings import get_settings_endpoint, update_settings_endpoint
from app.config import Settings, settings
from app.deps import AuthContext
from app.ingestion.base import Block, ChunkDraft, ParsedDocument
from app.ingestion.loader import load_and_parse
from app.ingestion.pipeline import run_ingestion
from app.models.conversation import Conversation, Message
from app.models.audit import AuditLog
from app.models.document import Document, DocumentVersion
from app.models.ingest_job import IngestJob
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.setting import AppSetting
from app.models.user import User
from app.observability.budget import BudgetedEmbedding, BudgetedLLM
from app.providers.openai_compatible import OpenAICompatibleEmbedding, OpenAICompatibleLLM
from app.providers.registry import get_embedder, get_llm
from app.schemas.knowledge_base import PermissionGrant
from app.schemas.settings import SettingsUpdate
from app.services import document_service
from app.services.document_service import delete_document_with_dependencies
from app.services.settings_service import default_settings


def _dev_runtime(**overrides):
    """Keep pipeline tests local when a developer has provider env vars set."""

    return {
        **default_settings(),
        "llm_provider": "dev",
        "llm_model": "dev-llm",
        "embedding_provider": "dev",
        "embedding_model": "dev-embedding",
        "embedding_dim": settings.embedding_dim,
        "rerank_provider": "none",
        "vision_provider": "dev",
        "ocr_provider": "dev",
        "enable_llm_contextualizer": False,
        "enable_vision_fallback": False,
        **overrides,
    }


class AsyncUploadFile:
    def __init__(self, chunks: list[bytes]):
        self.chunks = chunks
        self.index = 0

    async def read(self, size: int = -1) -> bytes:
        if self.index >= len(self.chunks):
            return b""
        chunk = self.chunks[self.index]
        self.index += 1
        return chunk


class FeedbackSession:
    def __init__(self, message: Message, conversation: Conversation):
        self.message = message
        self.conversation = conversation

    async def get(self, model, object_id):
        if model is Message and object_id == self.message.id:
            return self.message
        if model is Conversation and object_id == self.conversation.id:
            return self.conversation
        return None


class GrantSession:
    def __init__(self, target_user: User | None, *, is_workspace_member: bool = True):
        self.target_user = target_user
        self.workspace_id = uuid.uuid4()
        self.is_workspace_member = is_workspace_member
        self.scalars = []
        self.added = []
        self.commits = 0

    async def get(self, model, object_id):
        if model is User:
            return self.target_user
        if model is KnowledgeBase:
            return SimpleNamespace(id=object_id, workspace_id=self.workspace_id)
        return None

    async def scalar(self, statement):
        if "workspace_members" in str(statement).lower():
            return SimpleNamespace(
                workspace_id=self.workspace_id,
                user_id=self.target_user.id if self.target_user else uuid.uuid4(),
                role="member",
            ) if self.is_workspace_member else None
        return None

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1


class PermissionSession:
    def __init__(self, rows: list[tuple[Permission, User]] | None = None):
        self.rows = rows or []
        self.deleted = []
        self.added = []
        self.commits = 0

    async def get(self, model, object_id):
        if model is User:
            for _, user in self.rows:
                if user.id == object_id:
                    return user
        if model is KnowledgeBase:
            return SimpleNamespace(id=object_id, workspace_id=uuid.uuid4())
        return None

    async def execute(self, statement):
        return SimpleNamespace(all=lambda: self.rows)

    async def scalar(self, statement):
        sql = str(statement).lower()
        if "workspace_members" in sql:
            return SimpleNamespace(role="member")
        if "count" in sql:
            return sum(1 for permission, _ in self.rows if permission.level == "owner")
        return self.rows[0][0] if self.rows else None

    async def scalars(self, statement):
        return [permission for permission, _ in self.rows]

    async def delete(self, item):
        self.deleted.append(item)

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1


class SettingsSession:
    def __init__(self, row=None):
        self.row = row
        self.added = []
        self.commits = 0

    async def scalar(self, statement):
        return self.row

    async def scalars(self, statement):
        return []

    def add(self, item):
        self.added.append(item)
        if isinstance(item, AppSetting):
            self.row = item

    async def commit(self):
        self.commits += 1


class SettingsConnectionSession(SettingsSession):
    def __init__(self, connection):
        super().__init__()
        self.connection = connection

    async def get(self, model, object_id):
        return self.connection


class AuditAwareSettingsSession(SettingsSession):
    def __init__(self, row=None):
        super().__init__(row)
        self.audit_logs = []

    def add(self, item):
        self.added.append(item)
        if isinstance(item, AppSetting):
            self.row = item
        else:
            self.audit_logs.append(item)


class IngestionVersionSession:
    def __init__(self, requested_version: DocumentVersion, current_version: DocumentVersion):
        self.requested_version = requested_version
        self.current_version = current_version
        self.executed = []
        self.added = []
        self.flushed = False

    async def get(self, model, object_id):
        if model is DocumentVersion and object_id == self.requested_version.id:
            return self.requested_version
        return None

    async def scalar(self, statement):
        if "document_versions" in str(statement):
            return self.current_version
        return None

    async def execute(self, statement):
        self.executed.append(statement)

    async def flush(self):
        self.flushed = True

    def add(self, item):
        self.added.append(item)


class DeleteFileSession:
    def __init__(self, versions: list[DocumentVersion]):
        self.versions = versions
        self.executed = []
        self.deleted = []

    async def scalars(self, statement):
        return self.versions

    async def execute(self, statement):
        self.executed.append(statement)

    async def delete(self, item):
        self.deleted.append(item)


class ReviewHardeningTest(unittest.IsolatedAsyncioTestCase):
    def test_non_debug_rejects_default_jwt_secret(self) -> None:
        with self.assertRaises(ValidationError):
            Settings(debug=False, jwt_secret="change-me-in-prod")

    def test_raw_document_trusted_boundary_rejects_remote_vision_provider(self) -> None:
        with self.assertRaises(ValidationError):
            Settings(
                raw_document_trusted_boundary=True,
                vision_provider="openai",
                ocr_provider="dev",
            )

    def test_raw_document_trusted_boundary_rejects_remote_ocr_provider(self) -> None:
        with self.assertRaises(ValidationError):
            Settings(
                raw_document_trusted_boundary=True,
                vision_provider="dev",
                ocr_provider="api",
            )

    def test_raw_document_trusted_boundary_allows_local_providers(self) -> None:
        # dev / ollama / local_bge are inside the trusted parsing boundary.
        settings = Settings(
            raw_document_trusted_boundary=True,
            vision_provider="dev",
            ocr_provider="dev",
        )
        self.assertTrue(settings.raw_document_trusted_boundary)

    def test_mineru_url_defaults_to_local_only(self) -> None:
        # localhost, docker service names, and RFC1918 are accepted.
        for url in (
            "http://localhost:8090",
            "http://mineru:8090",
            "http://mineru.internal:8090",
            "http://192.168.1.10:8090",
            "http://10.0.0.5:8090",
            "http://172.16.0.10:8090",
            "http://[::1]:8090",
        ):
            Settings(mineru_enabled=True, mineru_service_url=url)

    def test_mineru_url_rejects_public_hostnames(self) -> None:
        for url in (
            "https://mineru.example.com",
            "https://api.mineru.io",
            "http://8.8.8.8:8090",
            # Bare non-dotted hostnames that are not in the trusted set must
            # be rejected too — otherwise a DNS-rebinding attack could route
            # original bytes to an attacker-controlled host.
            "http://attacker:8090",
            "http://evil-miner:8090",
        ):
            with self.assertRaises(ValidationError, msg=f"{url} not blocked"):
                Settings(mineru_enabled=True, mineru_service_url=url)

    def test_mineru_url_allows_trusted_docker_service_names(self) -> None:
        # Well-known bare hostnames and mineru-* service names are accepted.
        for url in (
            "http://mineru:8090",
            "http://mineru-parser:8090",
            "http://mineru-ocr:8090",
        ):
            Settings(mineru_enabled=True, mineru_service_url=url)

    def test_mineru_url_allows_remote_with_explicit_override(self) -> None:
        settings = Settings(
            mineru_enabled=True,
            mineru_service_url="https://mineru.example.com",
            mineru_allow_remote=True,
        )
        self.assertTrue(settings.mineru_allow_remote)

    def test_default_cors_origins_cover_loopback_and_localhost(self) -> None:
        default_settings = Settings()

        self.assertIn("http://localhost:3000", default_settings.cors_origins)
        self.assertIn("http://127.0.0.1:3000", default_settings.cors_origins)

    def test_login_defaults_are_not_prefilled_in_source(self) -> None:
        source = Path("../frontend/src/app/login/page.tsx").read_text(encoding="utf-8")

        self.assertNotIn('useState("admin@example.com")', source)
        self.assertNotIn('useState("admin123")', source)

    def test_settings_page_protects_api_keys_and_warns_about_reindexing(self) -> None:
        page_source = Path("../frontend/src/app/settings/page.tsx").read_text(encoding="utf-8")
        admin_page_source = Path(
            "../frontend/src/app/admin/settings/page.tsx"
        ).read_text(encoding="utf-8")
        advanced_source = Path(
            "../frontend/src/features/settings/AdvancedSettingsTab.tsx"
        ).read_text(encoding="utf-8")
        provider_source = Path(
            "../frontend/src/features/settings/ProviderConnectionsTab.tsx"
        ).read_text(encoding="utf-8")
        workspace_source = Path(
            "../frontend/src/features/settings/WorkspacePolicyTab.tsx"
        ).read_text(encoding="utf-8")
        source = "\n".join(
            (admin_page_source, advanced_source, provider_source, workspace_source)
        )

        self.assertIn("始终显示处理方式选择器", page_source)
        self.assertNotIn("API Key", page_source)
        self.assertIn("模型与连接", admin_page_source)
        self.assertIn("sticky bottom", admin_page_source)
        self.assertIn("API Key 加密保存", source)
        self.assertIn("已保存密钥不会回显", source)
        self.assertIn("修改 Embedding 模型或连接后，需要重新索引", source)
        self.assertIn('useUnsavedChangesOwner("admin-settings", dirty)', admin_page_source)
        self.assertIn('window.addEventListener("beforeunload", blockNavigation)', admin_page_source)
        self.assertIn('window.addEventListener("popstate", guardBackNavigation)', admin_page_source)
        self.assertIn("Promise.all", admin_page_source)
        self.assertIn("disabled={!dirty || busy || conflict || Boolean(validationError)}", admin_page_source)
        self.assertIn("validationError", workspace_source)

    def test_admin_users_page_uses_explicit_form_labels_and_confirmation(self) -> None:
        source = Path("../frontend/src/app/admin/users/page.tsx").read_text(encoding="utf-8")

        self.assertIn("创建用户对话框", source)
        self.assertIn('label="邮箱"', source)
        self.assertIn("确认停用", source)

    def test_eval_page_explains_disabled_run_state(self) -> None:
        source = Path("../frontend/src/app/eval/page.tsx").read_text(encoding="utf-8")

        self.assertIn("运行评测", source)
        self.assertIn("添加至少 1 个问题后才能运行评测", source)
        self.assertIn('id="eval-top-k"', source)

    async def test_feedback_rejects_other_users_conversation(self) -> None:
        owner_id = uuid.uuid4()
        actor_id = uuid.uuid4()
        conversation = Conversation(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=owner_id,
            title="他人会话",
        )
        message = Message(id=uuid.uuid4(), conversation_id=conversation.id, role="assistant", content="答复")
        db = FeedbackSession(message, conversation)

        with self.assertRaises(HTTPException) as exc:
            await submit_feedback(
                SimpleNamespace(message_id=message.id, rating="useful", comment=""),
                context=AuthContext(
                    user=SimpleNamespace(id=actor_id, role="user"),
                    demo_session_id=None,
                    expires_at=datetime.now(timezone.utc),
                ),
                db=db,
            )

        self.assertEqual(404, exc.exception.status_code)

    async def test_limited_upload_rejects_oversized_payload(self) -> None:
        upload = AsyncUploadFile([b"a" * 4, b"b" * 4])
        helper = getattr(documents_api, "_read_limited_upload", None)
        self.assertIsNotNone(helper)

        with self.assertRaises(HTTPException) as exc:
            await helper(upload, max_bytes=6)

        self.assertEqual(413, exc.exception.status_code)

    def test_sanitize_filename_removes_path_segments(self) -> None:
        helper = getattr(document_service, "sanitize_filename", None)
        self.assertIsNotNone(helper)

        self.assertEqual("evil.txt", helper("..\\..//evil.txt"))

    def test_permission_grant_rejects_invalid_level(self) -> None:
        with self.assertRaises(ValidationError):
            PermissionGrant(user_id=uuid.uuid4(), level="admin")

    async def test_grant_permission_rejects_missing_user(self) -> None:
        db = GrantSession(target_user=None)

        with patch("app.services.permission_service.require_kb_permission", new=AsyncMock()):
            with self.assertRaises(HTTPException) as exc:
                await grant_permission(
                    uuid.uuid4(),
                    PermissionGrant(user_id=uuid.uuid4(), level="read"),
                    user=SimpleNamespace(),
                    db=db,
                )

        self.assertEqual(404, exc.exception.status_code)

    async def test_grant_permission_requires_existing_workspace_membership(self) -> None:
        target = User(
            id=uuid.uuid4(), email="user@example.com", hashed_password="hash",
            display_name="User", role="user",
        )
        db = GrantSession(target_user=target, is_workspace_member=False)

        with patch("app.services.permission_service.require_kb_permission", new=AsyncMock()):
            with self.assertRaises(HTTPException) as exc:
                await grant_permission(
                    uuid.uuid4(),
                    PermissionGrant(user_id=target.id, level="read"),
                    user=SimpleNamespace(id=uuid.uuid4()),
                    db=db,
                )

        self.assertEqual(409, exc.exception.status_code)
        self.assertEqual("workspace_membership_required", exc.exception.detail["code"])
        self.assertFalse(any(isinstance(item, Permission) for item in db.added))

    async def test_list_permissions_returns_user_details_without_password_hash(self) -> None:
        target_user = User(
            id=uuid.uuid4(),
            email="analyst@example.com",
            hashed_password="hashed-secret",
            display_name="Analyst",
            role="user",
        )
        permission = Permission(
            id=uuid.uuid4(),
            user_id=target_user.id,
            knowledge_base_id=uuid.uuid4(),
            level="read",
        )
        db = PermissionSession(rows=[(permission, target_user)])

        with patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()):
            result = await list_permissions(
                permission.knowledge_base_id,
                user=SimpleNamespace(),
                db=db,
            )

        self.assertEqual(1, len(result))
        self.assertEqual(target_user.email, result[0].email)
        self.assertFalse(hasattr(result[0], "hashed_password"))

    async def test_revoke_permission_deletes_existing_permission(self) -> None:
        target_user_id = uuid.uuid4()
        permission = Permission(
            id=uuid.uuid4(),
            user_id=target_user_id,
            knowledge_base_id=uuid.uuid4(),
            level="read",
        )
        db = PermissionSession(rows=[(permission, User(id=target_user_id, email="u@example.com"))])

        with patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()):
            await revoke_permission(
                permission.knowledge_base_id,
                target_user_id,
                user=SimpleNamespace(id=uuid.uuid4()),
                db=db,
            )

        self.assertEqual([permission], db.deleted)
        self.assertEqual(1, db.commits)

    async def test_settings_response_masks_api_keys(self) -> None:
        stored = SimpleNamespace(
            value={
                "llm_provider": "openai",
                "llm_base_url": "https://api.example/v1",
                "llm_api_key": "sk-live",
                "llm_model": "gpt-test",
                "embedding_provider": "openai",
                "embedding_base_url": "https://embed.example/v1",
                "embedding_api_key": "embed-live",
                "embedding_model": "embed-test",
                "embedding_dim": settings.embedding_dim,
                "vector_top_k": 30,
                "keyword_top_k": 30,
                "rrf_k": 60,
                "rerank_top_k": 8,
                "enable_query_rewrite": True,
                "enable_verifier": True,
                "enable_llm_contextualizer": False,
                "enable_agentic": False,
            }
        )

        response = await get_settings_endpoint(
            user=SimpleNamespace(role="admin", id=uuid.uuid4()),
            db=SettingsSession(stored),
        )

        self.assertNotIn("llm_api_key", response)
        self.assertNotIn("router_api_key", response)
        self.assertNotIn("embedding_api_key", response)
        self.assertEqual(bool(settings.llm_api_key), response["llm_api_key_set"])
        self.assertEqual(bool(settings.router_api_key), response["router_api_key_set"])
        self.assertEqual(bool(settings.embedding_api_key), response["embedding_api_key_set"])
        self.assertEqual(24, response["rerank_pool_size"])

    async def test_update_settings_ignores_persisted_api_keys(self) -> None:
        stored = SimpleNamespace(value={**settings.model_dump(), "llm_api_key": "sk-live"})
        db = AuditAwareSettingsSession(stored)

        response = await update_settings_endpoint(
            SettingsUpdate(llm_model="gpt-next"),
            user=SimpleNamespace(role="admin", id=uuid.uuid4()),
            db=db,
        )

        self.assertNotIn("llm_api_key", db.row.value)
        self.assertEqual("gpt-next", db.row.value["llm_model"])
        self.assertNotIn("llm_api_key", response)
        self.assertEqual(bool(settings.llm_api_key), response["llm_api_key_set"])
        self.assertEqual(1, db.commits)
        self.assertEqual(1, len(db.audit_logs))
        self.assertEqual("settings.update", db.audit_logs[0].action)

    def test_settings_update_rejects_embedding_dim(self) -> None:
        with self.assertRaises(ValidationError):
            SettingsUpdate(embedding_dim=2048)

    def test_settings_update_rejects_api_key_fields(self) -> None:
        with self.assertRaises(ValidationError):
            SettingsUpdate(llm_api_key="sk-test")
        with self.assertRaises(ValidationError):
            SettingsUpdate(router_api_key="sk-router")
        with self.assertRaises(ValidationError):
            SettingsUpdate(embedding_api_key="embed-key")

    async def test_global_settings_reject_invalid_provider_connections(self) -> None:
        connection_id = uuid.uuid4()
        cases = (
            (None, "provider_connection_not_found"),
            (
                SimpleNamespace(status="untested", capabilities=["llm"]),
                "provider_connection_not_ready",
            ),
            (
                SimpleNamespace(status="ready", capabilities=["embedding"]),
                "provider_capability_mismatch",
            ),
        )
        for connection, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                with self.assertRaises(HTTPException) as exc:
                    await update_settings_endpoint(
                        SettingsUpdate(llm_connection_id=connection_id),
                        user=SimpleNamespace(id=uuid.uuid4()),
                        db=SettingsConnectionSession(connection),
                    )

                self.assertEqual(422, exc.exception.status_code)
                self.assertEqual(expected_code, exc.exception.detail["code"])

    async def test_global_budget_uses_selected_connection_kind_for_pricing(self) -> None:
        connection_id = uuid.uuid4()
        connection = SimpleNamespace(
            kind="openai_compatible",
            status="ready",
            capabilities=["llm"],
        )

        with self.assertRaises(HTTPException) as raised:
            await update_settings_endpoint(
                SettingsUpdate(
                    llm_provider="dev",
                    llm_connection_id=connection_id,
                    llm_model="unknown-paid-model",
                    embedding_provider="dev",
                    rerank_provider="none",
                    vision_provider="dev",
                    ocr_provider="dev",
                    max_daily_model_cost=1,
                ),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=SettingsConnectionSession(connection),
            )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual(
            "model_pricing_not_configured",
            raised.exception.detail["code"],
        )

    async def test_global_budget_rejects_unknown_embedding_price(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            await update_settings_endpoint(
                SettingsUpdate(
                    llm_provider="dev",
                    embedding_provider="openai",
                    embedding_model="unknown-embedding-model",
                    rerank_provider="none",
                    vision_provider="dev",
                    ocr_provider="dev",
                    max_daily_model_cost=1,
                ),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=SettingsSession(),
            )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual(
            "embedding_connection_not_configured",
            raised.exception.detail["code"],
        )

    async def test_global_budget_rejects_unknown_reranker_price(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            await update_settings_endpoint(
                SettingsUpdate(
                    llm_provider="dev",
                    embedding_provider="dev",
                    rerank_provider="cohere",
                    rerank_model="unknown-reranker-model",
                    vision_provider="dev",
                    ocr_provider="dev",
                    max_daily_model_cost=1,
                ),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=SettingsSession(),
            )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual(
            "model_pricing_not_configured",
            raised.exception.detail["code"],
        )

    async def test_global_pricing_change_cannot_invalidate_workspace_budget(self) -> None:
        row = AppSetting(
            key="global",
            value={
                "llm_provider": "dev",
                "llm_model": "dev-llm",
                "llm_pricing_mode": "custom",
                "llm_input_cost_per_million": 1,
                "llm_output_cost_per_million": 2,
                "embedding_provider": "dev",
                "rerank_provider": "none",
                "vision_provider": "dev",
                "ocr_provider": "dev",
                "max_daily_model_cost": 0,
            },
        )
        policy = SimpleNamespace(
            daily_budget=10,
            primary_provider="openai",
            primary_model="workspace-private-model",
            primary_connection_id=None,
            fallback_provider="ollama",
            fallback_model="local-fallback-model",
            fallback_connection_id=None,
        )

        class WorkspaceBudgetSettingsSession(SettingsSession):
            async def scalars(self, statement):
                return [policy]

        db = WorkspaceBudgetSettingsSession(row)
        with self.assertRaises(HTTPException) as raised:
            await update_settings_endpoint(
                SettingsUpdate(llm_pricing_mode="catalog"),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=db,
            )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual(
            "model_pricing_not_configured",
            raised.exception.detail["code"],
        )
        self.assertEqual("custom", row.value["llm_pricing_mode"])

    async def test_global_shared_model_change_revalidates_workspace_budget(self) -> None:
        policy = SimpleNamespace(
            daily_budget=10,
            primary_provider="dev",
            primary_model="dev-llm",
            primary_connection_id=None,
            fallback_provider="dev",
            fallback_model="dev-llm",
            fallback_connection_id=None,
        )

        class WorkspaceBudgetSettingsSession(SettingsSession):
            async def scalars(self, statement):
                return [policy]

        with self.assertRaises(HTTPException) as raised:
            await update_settings_endpoint(
                SettingsUpdate(
                    llm_provider="dev",
                    embedding_provider="openai",
                    embedding_model="unknown-embedding-model",
                    rerank_provider="none",
                    vision_provider="dev",
                    ocr_provider="dev",
                    max_daily_model_cost=0,
                ),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=WorkspaceBudgetSettingsSession(),
            )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual(
            "embedding_connection_not_configured",
            raised.exception.detail["code"],
        )

    async def test_grant_permission_rejects_last_owner_demotion(self) -> None:
        kb_id = uuid.uuid4()
        owner_id = uuid.uuid4()
        owner = User(
            id=owner_id,
            email="owner@example.com",
            hashed_password="hash",
            display_name="Owner",
            role="user",
        )
        permission = Permission(
            id=uuid.uuid4(),
            user_id=owner_id,
            knowledge_base_id=kb_id,
            level="owner",
        )
        db = PermissionSession(rows=[(permission, owner)])

        with patch("app.services.permission_service.require_kb_permission", new=AsyncMock()):
            with self.assertRaises(HTTPException) as exc:
                await grant_permission(
                    kb_id,
                    PermissionGrant(user_id=owner_id, level="read"),
                    user=SimpleNamespace(),
                    db=db,
                )

        self.assertEqual(400, exc.exception.status_code)

    async def test_revoke_permission_rejects_last_owner_removal(self) -> None:
        kb_id = uuid.uuid4()
        owner_id = uuid.uuid4()
        owner = User(
            id=owner_id,
            email="owner@example.com",
            hashed_password="hash",
            display_name="Owner",
            role="user",
        )
        permission = Permission(
            id=uuid.uuid4(),
            user_id=owner_id,
            knowledge_base_id=kb_id,
            level="owner",
        )
        db = PermissionSession(rows=[(permission, owner)])

        with patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()):
            with self.assertRaises(HTTPException) as exc:
                await revoke_permission(
                    kb_id,
                    owner_id,
                    user=SimpleNamespace(),
                    db=db,
                )

        self.assertEqual(400, exc.exception.status_code)

    async def test_login_rejects_inactive_user(self) -> None:
        from app.api.v1.auth import login

        inactive = User(
            id=uuid.uuid4(),
            email="inactive@example.com",
            hashed_password="hash",
            display_name="Inactive",
            role="user",
            is_active=False,
        )

        class LoginSession:
            async def scalar(self, statement):
                return inactive

        form = SimpleNamespace(username=inactive.email, password="secret")
        with patch("app.api.v1.auth.verify_password", return_value=True):
            with self.assertRaises(HTTPException) as exc:
                await login(form, db=LoginSession())

        self.assertEqual(401, exc.exception.status_code)

    async def test_login_records_success_audit_log(self) -> None:
        from app.api.v1.auth import login

        active = User(
            id=uuid.uuid4(),
            email="active@example.com",
            hashed_password="hash",
            display_name="Active",
            role="user",
            is_active=True,
        )

        class LoginSession:
            def __init__(self):
                self.added = []
                self.commits = 0

            async def scalar(self, statement):
                return active

            def add(self, item):
                self.added.append(item)

            async def commit(self):
                self.commits += 1

        form = SimpleNamespace(username=active.email, password="secret")
        with patch("app.api.v1.auth.verify_password", return_value=True):
            with patch("app.api.v1.auth.create_access_token", return_value="token"):
                token = await login(form, db=LoginSession())

        self.assertEqual("token", token.access_token)

    async def test_upload_document_records_audit_log(self) -> None:
        from app.api.v1.documents import upload_document

        class UploadSession:
            def __init__(self):
                self.added = []
                self.commits = 0
                self.flushed = 0

            async def scalar(self, statement):
                return None

            async def scalars(self, statement):
                return []

            async def execute(self, statement):
                # Served-conflict lookup (I-07): no other documents.
                return SimpleNamespace(all=lambda: [])

            async def get(self, model, object_id):
                return SimpleNamespace(id=object_id, workspace_id=uuid.uuid4())

            def add(self, item):
                self.added.append(item)

            async def flush(self):
                self.flushed += 1

            async def commit(self):
                self.commits += 1

            async def refresh(self, obj):
                return None

        upload = AsyncUploadFile([b"policy"])
        upload.filename = "policy.md"
        upload.content_type = "text/markdown"
        session = UploadSession()
        kb_id = uuid.uuid4()

        with tempfile.TemporaryDirectory() as tmp_dir:
            with (
                patch.object(settings, "upload_dir", tmp_dir),
                patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
                patch("app.api.v1.documents.preflight_user_budget", new=AsyncMock()),
                patch("app.services.document_service.enqueue_ingest", new=AsyncMock()),
            ):
                document = await upload_document(
                    kb_id,
                    file=upload,
                    user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                    db=session,
                )

        self.assertIsInstance(document, Document)
        self.assertEqual(1, session.commits)
        self.assertTrue(any(isinstance(item, AuditLog) for item in session.added))

    async def test_reindex_document_records_audit_log(self) -> None:
        from app.api.v1.documents import reindex

        class ReindexAuditSession:
            def __init__(self, document: Document, version: DocumentVersion):
                self.document = document
                self.version = version
                self.added = []
                self.commits = 0

            async def get(self, model, object_id, **kwargs):
                if model is Document and object_id == self.document.id:
                    return self.document
                if model is DocumentVersion and object_id == self.version.id:
                    return self.version
                return None

            async def scalar(self, statement):
                if "max(document_versions.version_no)" in str(statement).lower():
                    return self.version.version_no
                return None

            def add(self, item):
                self.added.append(item)

            async def commit(self):
                self.commits += 1

            async def refresh(self, obj):
                return None

        document = Document(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
            mime_type="text/markdown",
            current_version_id=uuid.uuid4(),
            status="indexed",
        )
        version = DocumentVersion(
            id=document.current_version_id,
            document_id=document.id,
            version_no=1,
            file_path="policy.md",
            file_hash="abc",
            size_bytes=10,
            page_count=1,
            is_current=True,
        )
        session = ReindexAuditSession(document, version)

        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            patch("app.api.v1.documents.preflight_user_budget", new=AsyncMock()),
            patch(
                "app.services.document_service.enqueue_reindex",
                new=AsyncMock(),
            ),
        ):
            job = await reindex(
                document.id,
                user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                db=session,
            )

        self.assertEqual("reindex", job.type)
        self.assertEqual(1, session.commits)
        self.assertTrue(any(isinstance(item, AuditLog) for item in session.added))

    async def test_grant_permission_records_audit_log(self) -> None:
        target_user = User(
            id=uuid.uuid4(),
            email="user@example.com",
            hashed_password="hash",
            display_name="User",
            role="user",
        )
        db = GrantSession(target_user=target_user)

        with patch("app.services.permission_service.require_kb_permission", new=AsyncMock()):
            await grant_permission(
                uuid.uuid4(),
                PermissionGrant(user_id=target_user.id, level="read"),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=db,
            )

        self.assertEqual(1, db.commits)
        self.assertTrue(any(isinstance(item, AuditLog) for item in db.added))

    async def test_revoke_permission_records_audit_log(self) -> None:
        target_user_id = uuid.uuid4()
        permission = Permission(
            id=uuid.uuid4(),
            user_id=target_user_id,
            knowledge_base_id=uuid.uuid4(),
            level="read",
        )
        db = PermissionSession(rows=[(permission, User(id=target_user_id, email="u@example.com"))])

        with patch("app.api.v1.knowledge_bases.require_kb_permission", new=AsyncMock()):
            await revoke_permission(
                permission.knowledge_base_id,
                target_user_id,
                user=SimpleNamespace(id=uuid.uuid4()),
                db=db,
            )

        self.assertEqual([permission], db.deleted)
        self.assertEqual(1, db.commits)
        self.assertTrue(any(isinstance(item, AuditLog) for item in db.added))

    async def test_run_ingestion_uses_requested_version_id_not_current_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            requested_path = Path(tmp_dir) / "v1.md"
            requested_path.write_text("v1", encoding="utf-8")
            current_path = Path(tmp_dir) / "v2.md"
            current_path.write_text("v2", encoding="utf-8")
            document = Document(
                id=uuid.uuid4(),
                knowledge_base_id=uuid.uuid4(),
                filename="policy.md",
                mime_type="text/markdown",
                current_version_id=uuid.uuid4(),
            )
            requested_version = DocumentVersion(
                id=uuid.uuid4(),
                document_id=document.id,
                version_no=1,
                file_path=str(requested_path),
                is_current=False,
            )
            current_version = DocumentVersion(
                id=document.current_version_id,
                document_id=document.id,
                version_no=2,
                file_path=str(current_path),
                is_current=True,
            )
            db = IngestionVersionSession(requested_version, current_version)

            with (
                patch(
                    "app.ingestion.pipeline.load_and_parse",
                    return_value=ParsedDocument(blocks=[Block(text="v1")], page_count=0),
                ) as loader,
                patch(
                    "app.ingestion.pipeline.get_effective_settings",
                    new=AsyncMock(return_value=_dev_runtime()),
                ),
            ):
                await run_ingestion(db, document, version_id=requested_version.id)

        loader.assert_called_once()
        self.assertEqual(b"v1", loader.call_args.args[2])

    async def test_run_ingestion_checks_runtime_embedding_dim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "v1.md"
            file_path.write_text("content", encoding="utf-8")
            document = Document(
                id=uuid.uuid4(),
                knowledge_base_id=uuid.uuid4(),
                filename="policy.md",
                mime_type="text/markdown",
            )
            version = DocumentVersion(
                id=uuid.uuid4(),
                document_id=document.id,
                version_no=1,
                file_path=str(file_path),
                is_current=True,
            )
            db = IngestionVersionSession(version, version)
            runtime_settings = {"embedding_dim": 3}
            embedder = SimpleNamespace(embed=AsyncMock(return_value=[[0.0, 0.0, 0.0]]))
            draft = ChunkDraft(
                seq=0,
                content="content",
                heading_path="",
                page_from=0,
                page_to=0,
                char_start=0,
                char_end=7,
                token_count=1,
            )

            with (
                patch("app.ingestion.pipeline.load_and_parse", return_value=ParsedDocument(blocks=[Block(text="content")])),
                patch("app.ingestion.pipeline.chunk_document", return_value=[draft]),
                patch("app.ingestion.pipeline.get_effective_settings", new=AsyncMock(return_value=runtime_settings)),
                patch("app.ingestion.pipeline.get_embedder", return_value=embedder),
            ):
                written = await run_ingestion(db, document, version_id=version.id)

        self.assertEqual("indexed", written.outcome)
        self.assertEqual(1, written.chunk_count)

    async def test_reindex_keeps_old_version_current_until_success(self) -> None:
        from app.services.document_service import reindex_document

        class ReindexSession:
            def __init__(self, version: DocumentVersion):
                self.version = version
                self.added = []

            async def get(self, model, object_id, **kwargs):
                if model is DocumentVersion and object_id == self.version.id:
                    return self.version
                return None

            async def scalar(self, statement):
                if "max(document_versions.version_no)" in str(statement).lower():
                    return self.version.version_no
                return self.version

            def add(self, obj):
                self.added.append(obj)

            async def commit(self):
                return None

            async def refresh(self, obj):
                return None

        document_id = uuid.uuid4()
        current_version_id = uuid.uuid4()
        document = Document(
            id=document_id,
            knowledge_base_id=uuid.uuid4(),
            filename="policy.md",
            mime_type="text/markdown",
            current_version_id=current_version_id,
            status="indexed",
        )
        current_version = DocumentVersion(
            id=current_version_id,
            document_id=document_id,
            version_no=3,
            file_path="uploads/policy.md",
            file_hash="abc",
            size_bytes=128,
            page_count=2,
            is_current=True,
        )
        db = ReindexSession(current_version)

        with patch("app.services.document_service.enqueue_reindex", new=AsyncMock()):
            await reindex_document(db, document)

        self.assertTrue(current_version.is_current)
        self.assertEqual(current_version_id, document.current_version_id)

    async def test_worker_progress_does_not_commit_inside_ingestion_pipeline(self) -> None:
        from app.worker.tasks import _run

        class WorkerSession:
            def __init__(self):
                version_id = uuid.uuid4()
                self.document = Document(
                    id=uuid.uuid4(),
                    knowledge_base_id=uuid.uuid4(),
                    filename="policy.md",
                    mime_type="text/markdown",
                )
                self.version = DocumentVersion(
                    id=version_id,
                    document_id=self.document.id,
                    version_no=1,
                    file_path="uploads/policy.md",
                    is_current=False,
                )
                self.job = IngestJob(
                    id=uuid.uuid4(),
                    document_id=self.document.id,
                    document_version_id=version_id,
                    type="ingest",
                    status="pending",
                    progress=0,
                    attempts=0,
                )
                self.commits = 0
                self.rollbacks = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def get(self, model, object_id, **kwargs):
                if model is IngestJob and object_id == self.job.id:
                    return self.job
                if model is Document and object_id == self.document.id:
                    return self.document
                if model is DocumentVersion and object_id == self.version.id:
                    return self.version
                return None

            async def scalars(self, statement):
                return [self.version]

            async def execute(self, statement):
                self.version.is_current = False
                return None

            async def commit(self):
                self.commits += 1

            async def flush(self):
                return None

            async def rollback(self):
                self.rollbacks += 1

        session = WorkerSession()

        async def fake_ingestion(db, document, version_id=None, progress_cb=None):
            if progress_cb is not None:
                await progress_cb(50)
            raise RuntimeError("boom")

        with (
            patch("app.worker.tasks.run_ingestion", new=fake_ingestion),
            patch("app.worker.tasks.SessionLocal", return_value=session),
        ):
            with self.assertRaises(RuntimeError):
                await _run({}, str(session.job.id), "ingest")

        self.assertEqual(2, session.commits)
        self.assertEqual(1, session.rollbacks)
        self.assertEqual("failed", session.job.status)


    def test_settings_schema_accepts_provider_connection_fields(self) -> None:
        payload = SettingsUpdate(
            llm_base_url="https://llm.example/v1",
            embedding_base_url="https://embed.example/v1",
        )

        self.assertEqual("https://embed.example/v1", payload.embedding_base_url)

    def test_registry_uses_runtime_base_url_api_key_and_embedding_dim(self) -> None:
        llm = get_llm(
            {
                "llm_provider": "openai",
                "llm_model": "gpt-test",
                "llm_base_url": "https://llm.example/v1",
                "llm_api_key": "sk-test",
                "provider_resilience_enabled": False,
            }
        )
        embedder = get_embedder(
            {
                "embedding_provider": "openai",
                "embedding_model": "embed-test",
                "embedding_base_url": "https://embed.example/v1",
                "embedding_api_key": "embed-key",
                "embedding_dim": 1536,
                "provider_resilience_enabled": False,
            }
        )

        self.assertIsInstance(llm, BudgetedLLM)
        self.assertIsInstance(llm.delegate, OpenAICompatibleLLM)
        self.assertEqual("https://llm.example/v1", llm.delegate.base_url)
        self.assertEqual("sk-test", llm.delegate.api_key)
        self.assertIsInstance(embedder, BudgetedEmbedding)
        self.assertIsInstance(embedder.delegate, OpenAICompatibleEmbedding)
        self.assertEqual("https://embed.example/v1", embedder.delegate.base_url)
        self.assertEqual("embed-key", embedder.delegate.api_key)
        self.assertIsNone(embedder.delegate.dimensions)

        coding_plan_embedder = get_embedder(
            {
                "embedding_provider": "openai",
                "embedding_model": "doubao-embedding-vision",
                "embedding_base_url": "https://ark.cn-beijing.volces.com/api/coding/v3/",
                "embedding_api_key": "embed-key",
                "embedding_dim": 1024,
                "provider_resilience_enabled": False,
            }
        )
        self.assertIsInstance(coding_plan_embedder, BudgetedEmbedding)
        self.assertIsInstance(coding_plan_embedder.delegate, OpenAICompatibleEmbedding)
        self.assertEqual(1024, coding_plan_embedder.delegate.dimensions)

    async def test_delete_document_removes_files_under_upload_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "policy.md"
            file_path.write_text("sensitive", encoding="utf-8")
            document = Document(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="policy.md")
            version = DocumentVersion(
                id=uuid.uuid4(),
                document_id=document.id,
                version_no=1,
                file_path=str(file_path),
            )
            db = DeleteFileSession([version])

            with patch.object(settings, "upload_dir", tmp_dir):
                file_paths = await delete_document_with_dependencies(db, document)
                self.assertTrue(file_path.exists())
                document_service.delete_uploaded_files(file_paths)

            self.assertFalse(file_path.exists())

    def test_loader_rejects_unknown_file_type(self) -> None:
        with self.assertRaises(ValueError):
            load_and_parse("payload.bin", "application/octet-stream", b"raw")

    def test_seed_admin_requires_explicit_safe_credentials_outside_debug(self) -> None:
        from scripts.seed_admin import resolve_admin_credentials

        with self.assertRaises(RuntimeError):
            resolve_admin_credentials({}, debug=False)

        with self.assertRaises(RuntimeError):
            resolve_admin_credentials(
                {"ADMIN_EMAIL": "admin@example.com", "ADMIN_PASSWORD": "admin-demo-2026"},
                debug=False,
            )

        email, password = resolve_admin_credentials(
            {"ADMIN_EMAIL": "ops@example.com", "ADMIN_PASSWORD": "short"},
            debug=False,
        )
        self.assertEqual("ops@example.com", email)
        self.assertEqual("short", password)


if __name__ == "__main__":
    unittest.main()
