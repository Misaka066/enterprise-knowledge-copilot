import json
import unittest
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.provider_connections import (
    test_connection as provider_connection_test_endpoint,
)
from app.config import Settings, settings
from app.models.provider_connection import ProviderConnection
from app.models.workspace import WorkspaceAiPolicy
from app.observability.budget import UserBudgetExceededError
from app.observability.cost_context import (
    CostAttribution,
    reset_cost_attribution,
    set_cost_attribution,
)
from app.providers.gateway import ProviderGateway
from app.schemas.provider_connection import ProviderConnectionCreate
from app.schemas.provider_connection import ProviderConnectionTestRequest
from app.services.provider_connection_service import (
    ProviderCredentialError,
    ProviderCredentialVault,
    create_provider_connection,
    provider_connection_metadata,
    resolve_connection_runtime,
    sync_environment_connections,
    test_provider_connection as probe_provider_connection,
)
from app.services.workspace_ai_policy import resolve_workspace_runtime_settings


class ProviderCredentialVaultTest(unittest.TestCase):
    def test_api_key_is_encrypted_at_rest_and_can_be_resolved(self) -> None:
        with (
            patch.object(settings, "debug", True),
            patch.object(settings, "provider_credentials_encryption_key", ""),
            patch.object(settings, "jwt_secret", "development-secret"),
        ):
            vault = ProviderCredentialVault()
            ciphertext = vault.seal("sk-sensitive-value")

            self.assertNotIn("sk-sensitive-value", ciphertext)
            self.assertEqual("sk-sensitive-value", vault.open(ciphertext))

    def test_public_connection_metadata_never_contains_ciphertext_or_api_key(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            name="OpenAI 主连接",
            kind="openai_compatible",
            base_url="https://example.test/v1",
            capabilities=["llm", "embedding"],
            credential_ciphertext="encrypted-payload",
            api_key_hint="1234",
            credential_source="database",
            status="ready",
            available_models=["model-a"],
            last_tested_at=None,
            last_test_message="连接可用。",
            is_read_only=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

        payload = provider_connection_metadata(connection).model_dump(mode="json")

        self.assertTrue(payload["api_key_configured"])
        self.assertEqual("1234", payload["api_key_hint"])
        self.assertNotIn("credential_ciphertext", payload)
        self.assertNotIn("api_key", payload)

    def test_embedding_runtime_exposes_model_availability_for_pricing(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://example.test/v1",
            capabilities=["embedding"],
            credential_source="none",
            available_models=["embedding-a", "embedding-b"],
        )

        runtime = resolve_connection_runtime(connection, "embedding")

        self.assertEqual(
            ["embedding-a", "embedding-b"],
            runtime["embedding_available_models"],
        )

    def test_credential_errors_preserve_capability_context(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://example.test/v1",
            capabilities=["embedding"],
            credential_source="database",
            credential_ciphertext=None,
            available_models=[],
        )

        with self.assertRaises(ProviderCredentialError) as raised:
            resolve_connection_runtime(connection, "embedding")

        self.assertEqual("provider_credentials_unavailable", raised.exception.code)
        self.assertEqual("embedding", raised.exception.capability)

    def test_missing_environment_credential_fails_closed_for_external_route(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://example.test/v1",
            capabilities=["embedding"],
            credential_source="environment",
            environment_key_name="__ITEM5_MISSING_ENV_KEY__",
            available_models=["embedding-a"],
        )

        with self.assertRaises(ProviderCredentialError) as raised:
            resolve_connection_runtime(connection, "embedding")

        self.assertEqual("provider_credentials_unavailable", raised.exception.code)
        self.assertEqual("embedding", raised.exception.capability)

    def test_whitespace_environment_credential_fails_closed_for_external_route(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://example.test/v1",
            capabilities=["embedding"],
            credential_source="environment",
            environment_key_name="embedding_api_key",
            available_models=["embedding-a"],
        )

        with patch.object(settings, "embedding_api_key", "   "):
            with self.assertRaises(ProviderCredentialError) as raised:
                resolve_connection_runtime(connection, "embedding")

        self.assertEqual("provider_credentials_unavailable", raised.exception.code)
        self.assertEqual("embedding", raised.exception.capability)

    def test_decrypted_empty_credential_fails_closed(self) -> None:
        with (
            patch.object(settings, "debug", True),
            patch.object(settings, "provider_credentials_encryption_key", ""),
            patch.object(settings, "jwt_secret", "development-secret"),
        ):
            vault = ProviderCredentialVault()
            ciphertext = f"v1:{vault._cipher().encrypt(b'   ').decode('ascii')}"
            connection = SimpleNamespace(
                id=uuid.uuid4(),
                kind="openai_compatible",
                base_url="https://example.test/v1",
                capabilities=["embedding"],
                credential_source="database",
                credential_ciphertext=ciphertext,
                available_models=["embedding-a"],
            )

            with self.assertRaises(ProviderCredentialError) as raised:
                resolve_connection_runtime(connection, "embedding")

        self.assertEqual("provider_credential_empty", raised.exception.code)
        self.assertEqual("embedding", raised.exception.capability)

    def test_environment_credential_may_be_empty_for_local_no_auth_routes(self) -> None:
        for kind in ("dev", "ollama", "local_bge"):
            with self.subTest(kind=kind):
                connection = SimpleNamespace(
                    id=uuid.uuid4(),
                    kind=kind,
                    base_url="",
                    capabilities=["embedding"],
                    credential_source="environment",
                    environment_key_name="__ITEM5_MISSING_ENV_KEY__",
                    available_models=["embedding-a"],
                )

                runtime = resolve_connection_runtime(connection, "embedding")

                self.assertEqual("", runtime["embedding_api_key"])

    def test_production_requires_explicit_provider_encryption_key(self) -> None:
        with self.assertRaises(ValidationError):
            Settings(debug=False, jwt_secret="safe-jwt-secret")

    def test_production_requires_agent_execution_encryption_key(self) -> None:
        with self.assertRaises(ValidationError):
            Settings(
                debug=False,
                jwt_secret="safe-jwt-secret",
                provider_credentials_encryption_key="provider-key-is-configured",
            )

    def test_debug_fallback_does_not_derive_from_jwt_secret(self) -> None:
        # finding-16: encryption key must be independent of jwt_secret.
        # Deriving from jwt_secret would let a JWT holder reverse the key.
        with (
            patch.object(settings, "debug", True),
            patch.object(settings, "provider_credentials_encryption_key", ""),
            patch.object(settings, "jwt_secret", "jwt-secret-A"),
        ):
            vault_a = ProviderCredentialVault()
            ciphertext_a = vault_a.seal("sk-probe")
        with (
            patch.object(settings, "debug", True),
            patch.object(settings, "provider_credentials_encryption_key", ""),
            patch.object(settings, "jwt_secret", "completely-different-jwt-secret-B"),
        ):
            vault_b = ProviderCredentialVault()
            # vault_b uses the same static debug seed as vault_a, so it can
            # decrypt vault_a's ciphertext — demonstrating that the fallback key
            # is NOT bound to jwt_secret. In production this fallback is disabled.
            self.assertEqual("sk-probe", vault_b.open(ciphertext_a))


class ProviderConnectionProbeTest(unittest.IsolatedAsyncioTestCase):
    def test_last_tested_at_persists_timezone_aware_values(self) -> None:
        self.assertTrue(ProviderConnection.__table__.c.last_tested_at.type.timezone)

    async def test_network_probe_ends_the_connection_lookup_transaction(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://provider.test/v1",
            capabilities=["llm"],
            credential_source="none",
            credential_ciphertext=None,
            environment_key_name=None,
            status="untested",
            last_tested_at=None,
            last_test_message=None,
            available_models=[],
        )
        db = AsyncMock(spec=AsyncSession)
        db.in_transaction.return_value = True
        db.get.return_value = connection

        async def respond(request: httpx.Request) -> httpx.Response:
            db.commit.assert_awaited_once()
            return httpx.Response(200, json={"data": [{"id": "model-v1"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await probe_provider_connection(db, connection, client=client)

        self.assertEqual("ready", result.status)
        db.get.assert_awaited_once_with(
            ProviderConnection,
            connection.id,
            populate_existing=True,
            with_for_update=True,
        )
        db.flush.assert_awaited_once()

    async def test_external_live_probe_uses_gateway_with_admin_attribution(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://provider.test/v1",
            capabilities=["llm"],
            credential_source="none",
            credential_ciphertext=None,
            environment_key_name=None,
            configuration_fingerprint=None,
            status="untested",
            last_tested_at=None,
            last_test_message=None,
            available_models=[],
        )
        db = AsyncMock(spec=AsyncSession)
        db.scalar.return_value = None
        db.in_transaction.return_value = True
        db.get.return_value = connection
        gateway = AsyncMock(spec=ProviderGateway)

        async def invoke(operation, **_kwargs):
            return await operation()

        gateway.invoke.side_effect = invoke

        async def respond(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "pong"}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                },
            )

        user_id = uuid.uuid4()
        attribution_token = set_cost_attribution(CostAttribution(user_id=user_id))
        try:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            ) as client:
                result = await probe_provider_connection(
                    db,
                    connection,
                    client=client,
                    request=ProviderConnectionTestRequest(
                        mode="live", capability="llm", model="model-a"
                    ),
                    gateway=gateway,
                    session_factory=lambda: None,
                )
        finally:
            reset_cost_attribution(attribution_token)

        self.assertEqual("ready", result.status)
        gateway.invoke.assert_awaited_once()
        call = gateway.invoke.await_args
        self.assertEqual("provider_probe", call.kwargs["context"].purpose)
        self.assertEqual(user_id, call.kwargs["context"].user_id)
        self.assertEqual("llm", call.kwargs["runtime_settings"]["provider_probe_capability"])
        self.assertEqual(
            {"request_price": 0.01},
            call.kwargs["runtime_settings"]["provider_probe_fallback_price"],
        )
        usage_response = httpx.Response(
            200,
            json={"usage": {"prompt_tokens": 2, "completion_tokens": 1}},
        )
        self.assertEqual((2, 1), call.kwargs["result_usage"](usage_response))

    async def test_live_probe_budget_rejection_is_an_explicit_429(self) -> None:
        exhausted = UserBudgetExceededError(
            budget_date=date(2026, 7, 23),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.01"),
        )
        user = SimpleNamespace(id=uuid.uuid4())
        db = AsyncMock(spec=AsyncSession)

        with (
            patch(
                "app.api.v1.provider_connections._connection_or_404",
                new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
            ),
            patch(
                "app.api.v1.provider_connections._test_as_admin",
                new=AsyncMock(side_effect=exhausted),
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                await provider_connection_test_endpoint(
                    uuid.uuid4(),
                    ProviderConnectionTestRequest(
                        mode="live", capability="llm", model="model-a"
                    ),
                    user=user,
                    db=db,
                )

        self.assertEqual(429, raised.exception.status_code)
        self.assertEqual(
            "user_budget_exhausted", raised.exception.detail["code"]
        )

    async def test_network_probe_discards_result_when_configuration_changes(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://old-provider.test/v1",
            capabilities=["llm"],
            credential_source="none",
            credential_ciphertext=None,
            environment_key_name=None,
            configuration_fingerprint=None,
            status="untested",
            last_tested_at=None,
            last_test_message=None,
            available_models=[],
        )
        concurrent = SimpleNamespace(
            **{
                **connection.__dict__,
                "base_url": "https://new-provider.test/v1",
                "status": "untested",
                "available_models": [],
            }
        )
        db = AsyncMock(spec=AsyncSession)
        db.in_transaction.return_value = True
        db.get.return_value = concurrent

        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"id": "stale-model"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await probe_provider_connection(db, connection, client=client)

        self.assertEqual("untested", result.status)
        self.assertIn("已更新", result.message)
        self.assertEqual([], result.available_models)
        self.assertEqual("untested", concurrent.status)
        db.flush.assert_not_awaited()

    async def test_slower_probe_cannot_overwrite_a_newer_result(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://provider.test/v1",
            capabilities=["llm"],
            credential_source="none",
            credential_ciphertext=None,
            environment_key_name=None,
            configuration_fingerprint=None,
            status="untested",
            last_tested_at=None,
            last_test_message=None,
            available_models=[],
        )
        newer_checked_at = datetime.now(timezone.utc)
        newer = SimpleNamespace(
            **{
                **connection.__dict__,
                "status": "ready",
                "last_tested_at": newer_checked_at,
                "last_test_message": "较新的检测结果。",
                "available_models": ["newer-model"],
            }
        )
        db = AsyncMock(spec=AsyncSession)
        db.in_transaction.return_value = True
        db.get.return_value = newer

        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"id": "stale-model"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await probe_provider_connection(db, connection, client=client)

        self.assertEqual("ready", result.status)
        self.assertEqual("较新的检测结果。", result.message)
        self.assertEqual(["newer-model"], result.available_models)
        self.assertEqual(newer_checked_at, result.checked_at)
        db.flush.assert_not_awaited()

    async def test_local_bge_starts_untested_until_endpoint_probe_succeeds(self) -> None:
        class Session:
            def __init__(self) -> None:
                self.connection = None

            def add(self, connection) -> None:
                self.connection = connection

            async def flush(self) -> None:
                return None

        session = Session()
        connection = await create_provider_connection(
            session,
            ProviderConnectionCreate(
                name="本地 BGE",
                kind="local_bge",
                base_url="http://bge.internal/v1",
                capabilities=["embedding"],
            ),
            actor_id=uuid.uuid4(),
        )

        self.assertIs(session.connection, connection)
        self.assertEqual("untested", connection.status)

    async def test_local_bge_with_empty_endpoint_is_incompatible(self) -> None:
        connection = SimpleNamespace(
            kind="local_bge",
            base_url="",
            capabilities=["embedding"],
            status="untested",
            last_tested_at=None,
            last_test_message=None,
            available_models=[],
        )

        class Session:
            async def flush(self) -> None:
                return None

        result = await probe_provider_connection(Session(), connection)

        self.assertEqual("incompatible", result.status)
        self.assertEqual("incompatible", connection.status)
        self.assertIn("Provider 地址", result.message)

    async def test_auth_failure_is_actionable_without_echoing_provider_body(self) -> None:
        with (
            patch.object(settings, "debug", True),
            patch.object(settings, "provider_credentials_encryption_key", ""),
            patch.object(settings, "jwt_secret", "development-secret"),
        ):
            connection = SimpleNamespace(
                id=uuid.uuid4(),
                kind="openai_compatible",
                base_url="https://provider.test/v1",
                capabilities=["llm"],
                credential_source="database",
                credential_ciphertext=ProviderCredentialVault().seal("sk-secret"),
                environment_key_name=None,
                status="untested",
                last_tested_at=None,
                last_test_message=None,
                available_models=[],
            )

            class Session:
                async def flush(self):
                    return None

            async def respond(request: httpx.Request) -> httpx.Response:
                return httpx.Response(401, text="upstream-secret-diagnostic")

            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                result = await probe_provider_connection(Session(), connection, client=client)

        self.assertEqual("auth_failed", result.status)
        self.assertIn("API Key", result.message)
        self.assertNotIn("upstream-secret-diagnostic", result.message)

    async def test_missing_models_endpoint_requires_live_test_instead_of_incompatible(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://provider.test/v1",
            capabilities=["llm"],
            credential_source="none",
            credential_ciphertext=None,
            environment_key_name=None,
            status="untested",
            last_tested_at=None,
            last_test_message=None,
            available_models=[],
        )

        class Session:
            async def flush(self):
                return None

        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await probe_provider_connection(Session(), connection, client=client)

        # 404 未校验凭证:不得直接 ready 进入生产路由,必须先真实验证。
        self.assertEqual("untested", result.status)
        self.assertIn("真实验证", result.message)
        self.assertEqual("unsupported", result.model_discovery_status)
        self.assertIn("不支持模型目录", result.model_discovery_message)

    async def test_discovered_models_are_not_reported_as_live_verified(self) -> None:
        now = datetime.now(timezone.utc)
        connection = SimpleNamespace(
            id=uuid.uuid4(), name="Provider", kind="openai_compatible",
            base_url="https://provider.test/v1", capabilities=["llm"],
            credential_source="none", credential_ciphertext=None, api_key_hint=None,
            status="ready", available_models=["catalog-model"],
            discovered_models=["catalog-model"], verified_models=[],
            model_discovery_status="ready", model_discovery_message="连接可用。",
            models_refreshed_at=now, catalog_provider_id=None,
            configuration_fingerprint=None, last_tested_at=now,
            last_test_message="连接可用。", is_read_only=False,
            created_at=now, updated_at=now,
        )

        payload = provider_connection_metadata(connection)

        self.assertEqual(["catalog-model"], payload.discovered_models)
        self.assertEqual([], payload.verified_models)

    async def test_probe_blocks_http_scheme(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(), kind="openai_compatible",
            base_url="http://provider.test/v1", capabilities=["llm"],
            credential_source="none", credential_ciphertext=None,
            environment_key_name=None, status="untested",
            last_tested_at=None, last_test_message=None, available_models=[],
        )

        class Session:
            async def flush(self):
                return None

        # No mock client needed: the request must never leave the process.
        result = await probe_provider_connection(Session(), connection)
        self.assertEqual("incompatible", result.status)
        self.assertIn("不安全", result.message)

    async def test_probe_blocks_loopback_and_private_ips(self) -> None:
        class Session:
            async def flush(self):
                return None

        for base_url in (
            "https://127.0.0.1/v1",
            "https://10.0.0.5/v1",
            "https://172.16.0.1/v1",
            "https://192.168.1.1/v1",
            "https://169.254.169.254/latest/meta-data",
            "https://[::1]/v1",
        ):
            connection = SimpleNamespace(
                id=uuid.uuid4(), kind="openai_compatible",
                base_url=base_url, capabilities=["llm"],
                credential_source="none", credential_ciphertext=None,
                environment_key_name=None, status="untested",
                last_tested_at=None, last_test_message=None, available_models=[],
            )
            result = await probe_provider_connection(Session(), connection)
            self.assertEqual("incompatible", result.status, f"{base_url} not blocked")
            self.assertIn("不安全", result.message)

    async def test_probe_blocks_localhost_hostnames(self) -> None:
        class Session:
            async def flush(self):
                return None

        for base_url in ("https://localhost/v1", "https://api.localhost/v1"):
            connection = SimpleNamespace(
                id=uuid.uuid4(), kind="openai_compatible",
                base_url=base_url, capabilities=["llm"],
                credential_source="none", credential_ciphertext=None,
                environment_key_name=None, status="untested",
                last_tested_at=None, last_test_message=None, available_models=[],
            )
            result = await probe_provider_connection(Session(), connection)
            self.assertEqual("incompatible", result.status, f"{base_url} not blocked")

    async def test_failed_discovery_preserves_verified_models(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(), kind="openai_compatible",
            base_url="https://provider.test/v1", capabilities=["llm"],
            credential_source="none", credential_ciphertext=None,
            environment_key_name=None, configuration_fingerprint=None,
            status="ready", last_tested_at=None, last_test_message="连接可用。",
            available_models=["verified-model"], discovered_models=[],
            verified_models=["verified-model"], model_discovery_status="ready",
            model_discovery_message="连接可用。", models_refreshed_at=None,
        )

        class Session:
            async def flush(self):
                return None

        async def timeout(_request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timeout")

        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
            result = await probe_provider_connection(Session(), connection, client=client)

        self.assertEqual("ready", result.status)
        self.assertEqual("timeout", result.model_discovery_status)
        self.assertEqual(["verified-model"], result.verified_models)
        self.assertEqual(["verified-model"], result.available_models)

    async def test_live_verification_adds_model_without_replacing_catalog(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(), kind="openai_compatible",
            base_url="https://provider.test/v1", capabilities=["llm"],
            credential_source="none", credential_ciphertext=None,
            environment_key_name=None, configuration_fingerprint=None,
            status="ready", last_tested_at=None, last_test_message="连接可用。",
            available_models=["catalog-model"], discovered_models=["catalog-model"],
            verified_models=[], model_discovery_status="ready",
            model_discovery_message="连接可用。", models_refreshed_at=None,
        )

        class Session:
            async def flush(self):
                return None

        async def respond(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"choices": [{"message": {"content": "pong"}}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await probe_provider_connection(
                Session(), connection, client=client,
                request=ProviderConnectionTestRequest(
                    mode="live", capability="llm", model="verified-model"
                ),
            )

        self.assertEqual(["catalog-model"], result.discovered_models)
        self.assertEqual(["verified-model"], result.verified_models)
        self.assertEqual(["catalog-model", "verified-model"], result.available_models)

    async def test_live_embedding_rejects_dimension_mismatch(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://provider.test/v1",
            capabilities=["embedding"],
            credential_source="none",
            credential_ciphertext=None,
            environment_key_name=None,
            status="untested",
            last_tested_at=None,
            last_test_message=None,
            available_models=[],
        )

        class Session:
            async def flush(self):
                return None

        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await probe_provider_connection(
                Session(),
                connection,
                client=client,
                request=ProviderConnectionTestRequest(
                    mode="live", capability="embedding", model="embed", embedding_dim=3
                ),
            )

        self.assertEqual("incompatible", result.status)
        self.assertIn("维度", result.message)

    async def test_live_coding_plan_embedding_requests_configured_dimensions(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://ark.cn-beijing.volces.com/api/coding/v3",
            capabilities=["embedding"],
            credential_source="none",
            credential_ciphertext=None,
            environment_key_name=None,
            status="untested",
            last_tested_at=None,
            last_test_message=None,
            available_models=[],
        )

        class Session:
            async def flush(self):
                return None

        async def respond(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            self.assertEqual(3, payload["dimensions"])
            return httpx.Response(
                200, json={"data": [{"embedding": [0.1, 0.2, 0.3]}]}
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await probe_provider_connection(
                Session(),
                connection,
                client=client,
                request=ProviderConnectionTestRequest(
                    mode="live",
                    capability="embedding",
                    model="doubao-embedding-vision",
                    embedding_dim=3,
                ),
            )

        self.assertEqual("ready", result.status)

    async def test_live_ark_embedding_uses_multimodal_protocol(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="ark_multimodal",
            base_url="https://ark.cn-beijing.volces.com/api/v3",
            capabilities=["embedding"],
            credential_source="none",
            credential_ciphertext=None,
            environment_key_name=None,
            status="untested",
            last_tested_at=None,
            last_test_message=None,
            available_models=[],
        )

        class Session:
            async def flush(self):
                return None

        async def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual("/api/v3/embeddings/multimodal", request.url.path)
            payload = json.loads(request.content)
            self.assertEqual(3, payload["dimensions"])
            self.assertEqual("text", payload["input"][0]["type"])
            return httpx.Response(200, json={"data": {"embedding": [0.1, 0.2, 0.3]}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await probe_provider_connection(
                Session(),
                connection,
                client=client,
                request=ProviderConnectionTestRequest(
                    mode="live",
                    capability="embedding",
                    model="doubao-embedding-vision-251215",
                    embedding_dim=3,
                ),
            )

        self.assertEqual("ready", result.status)

    async def test_live_ark_embedding_requires_explicit_dimensions(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="ark_multimodal",
            base_url="https://ark.cn-beijing.volces.com/api/v3",
            capabilities=["embedding"],
            credential_source="none",
            credential_ciphertext=None,
            environment_key_name=None,
            status="untested",
            last_tested_at=None,
            last_test_message=None,
            available_models=[],
        )

        class Session:
            async def flush(self):
                return None

        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: None)) as client:
            result = await probe_provider_connection(
                Session(),
                connection,
                client=client,
                request=ProviderConnectionTestRequest(
                    mode="live",
                    capability="embedding",
                    model="doubao-embedding-vision-251215",
                ),
            )

        self.assertEqual("untested", result.status)
        self.assertIn("维度", result.message)

    async def test_live_llm_rejects_success_status_with_invalid_payload(self) -> None:
        connection = SimpleNamespace(
            id=uuid.uuid4(),
            kind="openai_compatible",
            base_url="https://provider.test/v1",
            capabilities=["llm"],
            credential_source="none",
            credential_ciphertext=None,
            environment_key_name=None,
            status="untested",
            last_tested_at=None,
            last_test_message=None,
            available_models=[],
        )

        class Session:
            async def flush(self):
                return None

        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"status": "ok"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await probe_provider_connection(
                Session(),
                connection,
                client=client,
                request=ProviderConnectionTestRequest(
                    mode="live", capability="llm", model="model-a"
                ),
            )

        self.assertEqual("incompatible", result.status)
        self.assertIn("格式", result.message)


class EnvironmentConnectionSyncTest(unittest.IsolatedAsyncioTestCase):
    async def test_unchanged_environment_connection_keeps_ready_status(self) -> None:
        connection = SimpleNamespace(
            name="部署环境 · 生成模型",
            kind="openai_compatible",
            base_url="https://provider.test/v1",
            capabilities=["llm"],
            credential_source="environment",
            environment_key_name="llm_api_key",
            catalog_provider_id="provider-test",
            configuration_fingerprint="same",
            is_read_only=True,
            status="ready",
            available_models=["model-a"],
            last_test_message="连接可用。",
        )

        class Session:
            async def execute(self, statement, params=None):
                return None

            async def scalar(self, statement):
                return connection

            async def flush(self):
                return None

            def add(self, item):
                raise AssertionError("must update existing deployment connection")

        spec = {
            "name": connection.name,
            "capability": "llm",
            "provider": "openai",
            "base_url": connection.base_url,
            "environment_key_name": "llm_api_key",
            "catalog_provider_id": "provider-test",
        }
        with (
            patch("app.services.provider_connection_service._environment_specs", return_value=[spec]),
            patch("app.services.provider_connection_service._environment_fingerprint", return_value="same"),
        ):
            await sync_environment_connections(Session())

        self.assertEqual("ready", connection.status)
        self.assertEqual(["model-a"], connection.available_models)

    async def test_changed_environment_connection_requires_revalidation(self) -> None:
        connection = SimpleNamespace(
            name="部署环境 · 生成模型",
            kind="openai_compatible",
            base_url="https://old.test/v1",
            capabilities=["llm"],
            credential_source="environment",
            environment_key_name="llm_api_key",
            catalog_provider_id=None,
            configuration_fingerprint="old",
            is_read_only=True,
            status="ready",
            available_models=["old-model"],
            last_test_message="连接可用。",
        )

        class Session:
            async def execute(self, statement, params=None):
                return None

            async def scalar(self, statement):
                return connection

            async def flush(self):
                return None

        spec = {
            "name": connection.name,
            "capability": "llm",
            "provider": "openai",
            "base_url": "https://new.test/v1",
            "environment_key_name": "llm_api_key",
            "catalog_provider_id": "provider-test",
        }
        with (
            patch("app.services.provider_connection_service._environment_specs", return_value=[spec]),
            patch("app.services.provider_connection_service._environment_fingerprint", return_value="new"),
        ):
            await sync_environment_connections(Session())

        self.assertEqual("untested", connection.status)
        self.assertEqual([settings.llm_model], connection.available_models)
        self.assertEqual("unsupported", connection.model_discovery_status)
        self.assertEqual("https://new.test/v1", connection.base_url)

    async def test_changed_dev_connection_stays_ready_without_external_url(self) -> None:
        connection = SimpleNamespace(
            name="部署环境 · 生成模型",
            kind="openai_compatible",
            base_url="https://old.test/v1",
            capabilities=["llm"],
            credential_source="environment",
            environment_key_name="llm_api_key",
            catalog_provider_id=None,
            configuration_fingerprint="old",
            is_read_only=True,
            status="untested",
            available_models=[],
            last_test_message=None,
        )

        class Session:
            async def execute(self, statement, params=None): return None
            async def scalar(self, statement): return connection
            async def flush(self): return None

        spec = {
            "name": connection.name,
            "capability": "llm",
            "provider": "dev",
            "base_url": "https://api.openai.com/v1",
            "environment_key_name": "llm_api_key",
            "catalog_provider_id": None,
        }
        with (
            patch("app.services.provider_connection_service._environment_specs", return_value=[spec]),
            patch("app.services.provider_connection_service._environment_fingerprint", return_value="new"),
            patch.object(settings, "llm_model", "dev-llm"),
        ):
            await sync_environment_connections(Session())

        self.assertEqual("ready", connection.status)
        self.assertEqual("", connection.base_url)
        self.assertEqual(["dev-llm"], connection.available_models)
        self.assertIn("不会调用真实模型", connection.last_test_message)


class WorkspaceConnectionResolutionTest(unittest.IsolatedAsyncioTestCase):
    async def test_missing_fallback_credential_does_not_break_primary_runtime(self) -> None:
        workspace_id = uuid.uuid4()
        primary_id = uuid.uuid4()
        fallback_id = uuid.uuid4()
        policy = SimpleNamespace(
            daily_budget=0,
            soft_threshold_percent=80,
            hard_threshold_percent=120,
            primary_connection_id=primary_id,
            fallback_connection_id=fallback_id,
            primary_provider="",
            primary_model="primary-model",
            fallback_provider="",
            fallback_model="fallback-model",
            max_prompt_tokens=6000,
            max_output_tokens=4096,
            override_until=None,
        )

        class Session:
            async def scalar(self, statement):
                # get_workspace_policy() then the workspace bucket lookup.
                return policy if statement.column_descriptions[0]["entity"] is WorkspaceAiPolicy else None

        async def require_ready(_db, connection_id, _capability):
            return SimpleNamespace(id=connection_id)

        def resolve(connection, _capability):
            if connection.id == fallback_id:
                raise ProviderCredentialError(
                    "provider_credentials_unavailable", capability="llm"
                )
            return {
                "llm_connection_id": str(primary_id),
                "llm_provider": "openai",
                "llm_model": "primary-model",
                "llm_api_key": "primary-secret",
            }

        with (
            patch(
                "app.services.workspace_ai_policy.require_ready_provider_connection",
                new=require_ready,
            ),
            patch(
                "app.services.workspace_ai_policy.resolve_connection_runtime",
                side_effect=resolve,
            ),
            patch(
                "app.services.workspace_ai_policy.attach_approved_quote",
                new=AsyncMock(),
            ),
        ):
            runtime, budget = await resolve_workspace_runtime_settings(
                Session(), workspace_id, {"llm_provider": "dev", "llm_model": "dev-llm"}
            )

        self.assertEqual("primary-model", runtime["llm_model"])
        self.assertNotIn("llm_fallback", runtime)
        self.assertEqual("primary", budget["state"])
    async def test_incomplete_legacy_connection_keeps_global_runtime(self) -> None:
        workspace_id = uuid.uuid4()
        connection_id = uuid.uuid4()
        policy = SimpleNamespace(
            daily_budget=0,
            soft_threshold_percent=80,
            hard_threshold_percent=120,
            primary_connection_id=connection_id,
            fallback_connection_id=None,
            primary_provider="",
            primary_model=" ",
            fallback_provider="",
            fallback_model="",
            max_prompt_tokens=6000,
            max_output_tokens=4096,
            override_until=None,
        )

        class Session:
            def __init__(self) -> None:
                self.scalar_calls = 0

            async def scalar(self, statement):
                self.scalar_calls += 1
                return policy if self.scalar_calls == 1 else None

            async def get(self, model, key):
                raise AssertionError("incomplete connection must not be resolved")

        runtime, budget = await resolve_workspace_runtime_settings(
            Session(),
            workspace_id,
            {"llm_provider": "dev", "llm_model": "global-model"},
        )

        self.assertEqual("dev", runtime["llm_provider"])
        self.assertEqual("global-model", runtime["llm_model"])
        self.assertIsNone(budget["connection_id"])

    async def test_workspace_primary_connection_supplies_secret_and_output_policy(self) -> None:
        workspace_id = uuid.uuid4()
        connection_id = uuid.uuid4()
        with (
            patch.object(settings, "debug", True),
            patch.object(settings, "provider_credentials_encryption_key", ""),
            patch.object(settings, "jwt_secret", "development-secret"),
        ):
            ciphertext = ProviderCredentialVault().seal("sk-workspace-secret")
            connection = SimpleNamespace(
                id=connection_id,
                kind="openai_compatible",
                base_url="https://provider.test/v1",
                capabilities=["llm"],
                status="ready",
                credential_source="database",
                credential_ciphertext=ciphertext,
                environment_key_name=None,
            )
            policy = SimpleNamespace(
                daily_budget=0,
                soft_threshold_percent=80,
                hard_threshold_percent=120,
                primary_connection_id=connection_id,
                fallback_connection_id=None,
                primary_provider="",
                primary_model="model-primary",
                fallback_provider="",
                fallback_model="",
                max_prompt_tokens=6000,
                max_output_tokens=8192,
                override_until=None,
            )

            class Session:
                def __init__(self) -> None:
                    self.scalar_calls = 0

                async def scalar(self, statement):
                    self.scalar_calls += 1
                    return policy if self.scalar_calls == 1 else None

                async def get(self, model, key):
                    return connection if key == connection_id else None

            runtime, _ = await resolve_workspace_runtime_settings(
                Session(), workspace_id, {"llm_provider": "dev", "llm_model": "legacy"}
            )

        self.assertEqual("openai", runtime["llm_provider"])
        self.assertEqual("model-primary", runtime["llm_model"])
        self.assertEqual("sk-workspace-secret", runtime["llm_api_key"])
        self.assertEqual(8192, runtime["llm_max_output_tokens"])
        self.assertEqual(str(connection_id), runtime["provider_connection_id"])

    async def test_workspace_merges_workspace_and_platform_fallbacks_in_order(self) -> None:
        workspace_id = uuid.uuid4()
        primary_id = uuid.uuid4()
        ws_fallback_id = uuid.uuid4()
        platform_fallback_id = uuid.uuid4()
        policy = SimpleNamespace(
            daily_budget=0,
            soft_threshold_percent=80,
            hard_threshold_percent=120,
            primary_connection_id=primary_id,
            fallback_connection_id=ws_fallback_id,
            primary_provider="",
            primary_model="primary-model",
            fallback_provider="",
            fallback_model="ws-backup-model",
            max_prompt_tokens=6000,
            max_output_tokens=4096,
            override_until=None,
        )

        class Session:
            async def scalar(self, statement):
                return policy if statement.column_descriptions[0]["entity"] is WorkspaceAiPolicy else None

        async def require_ready(_db, connection_id, _capability):
            return SimpleNamespace(id=connection_id)

        def resolve(connection, _capability):
            if connection.id == primary_id:
                return {
                    "llm_connection_id": str(primary_id),
                    "llm_provider": "openai",
                    "llm_base_url": "https://primary.test/v1",
                    "llm_api_key": "sk-p",
                }
            return {
                "llm_connection_id": str(ws_fallback_id),
                "llm_provider": "openai",
                "llm_base_url": "https://ws-backup.test/v1",
                "llm_api_key": "sk-ws",
            }

        base_runtime = {
            "llm_provider": "dev",
            "llm_model": "dev-llm",
            "llm_fallbacks": [
                {
                    "llm_connection_id": str(ws_fallback_id),
                    "llm_provider": "openai",
                    "llm_base_url": "https://ws-backup.test/v1",
                    "llm_api_key": "sk-ws",
                    "llm_model": "ws-backup-model",
                },
                {
                    "llm_connection_id": str(platform_fallback_id),
                    "llm_provider": "openai",
                    "llm_base_url": "https://platform-backup.test/v1",
                    "llm_api_key": "sk-plat",
                    "llm_model": "platform-backup-model",
                },
            ],
        }

        with (
            patch(
                "app.services.workspace_ai_policy.require_ready_provider_connection",
                new=require_ready,
            ),
            patch(
                "app.services.workspace_ai_policy.resolve_connection_runtime",
                side_effect=resolve,
            ),
            patch(
                "app.services.workspace_ai_policy.attach_approved_quote",
                new=AsyncMock(),
            ),
        ):
            runtime, budget = await resolve_workspace_runtime_settings(
                Session(), workspace_id, base_runtime
            )

        self.assertTrue(budget["fallback_configured"])
        self.assertEqual(
            ["ws-backup-model", "platform-backup-model"],
            [item["llm_model"] for item in runtime["llm_fallbacks"]],
        )
        self.assertEqual("ws-backup-model", runtime["llm_fallback"]["llm_model"])

    async def test_delete_connection_blocks_when_referenced_in_fallback_routes(self) -> None:
        from app.services.provider_connection_service import (
            ProviderConnectionInUse,
            delete_provider_connection,
        )

        connection_id = uuid.uuid4()
        connection = SimpleNamespace(id=connection_id, is_read_only=False)

        class Session:
            def __init__(self) -> None:
                self.calls = 0

            async def scalar(self, _statement):
                self.calls += 1
                if self.calls == 1:
                    return None
                return SimpleNamespace(
                    value={
                        "llm_fallback_routes": [
                            {"connection_id": str(connection_id), "model": "backup-m"}
                        ]
                    }
                )

            async def delete(self, _obj):
                raise AssertionError("referenced fallback connection must not be deleted")

        with self.assertRaises(ProviderConnectionInUse) as ctx:
            await delete_provider_connection(Session(), connection)
        self.assertIn("global_settings", ctx.exception.references)

    async def test_get_effective_settings_resolves_platform_fallback_chains(self) -> None:
        from app.services.provider_connection_service import (
            ProviderConnectionConfigurationError,
        )
        from app.services.settings_service import get_effective_settings

        primary_id = uuid.uuid4()
        backup_ok_id = uuid.uuid4()
        backup_bad_id = uuid.uuid4()
        rerank_backup_id = uuid.uuid4()

        stored = {
            "llm_connection_id": str(primary_id),
            "llm_model": "primary-chat",
            "llm_fallback_routes": [
                {"connection_id": str(backup_bad_id), "model": "bad-model"},
                {"connection_id": str(backup_ok_id), "model": "backup-chat"},
            ],
            "rerank_fallback_routes": [
                {"connection_id": str(rerank_backup_id), "model": "backup-rerank"},
            ],
        }

        async def require_ready(_db, conn_id, _cap):
            if conn_id == backup_bad_id:
                raise ProviderConnectionConfigurationError("provider_connection_not_ready", "llm")
            return SimpleNamespace(id=conn_id)

        def resolve(conn, cap):
            if cap == "rerank":
                return {
                    "rerank_connection_id": str(conn.id),
                    "rerank_provider": "api",
                    "rerank_base_url": "https://rerank-backup.test/v1",
                    "rerank_api_key": "rk-backup",
                }
            return {
                "llm_connection_id": str(conn.id),
                "llm_provider": "openai",
                "llm_base_url": f"https://{conn.id}.test/v1",
                "llm_api_key": f"sk-{conn.id}",
            }

        class Session:
            async def scalar(self, _stmt):
                return SimpleNamespace(value=stored)

        with (
            patch(
                "app.services.settings_service.require_ready_provider_connection",
                new=require_ready,
            ),
            patch(
                "app.services.settings_service.resolve_connection_runtime",
                side_effect=resolve,
            ),
            patch(
                "app.services.settings_service.attach_approved_quote",
                new=AsyncMock(),
            ),
        ):
            runtime = await get_effective_settings(Session())

        self.assertEqual(1, len(runtime["llm_fallbacks"]))
        self.assertEqual("backup-chat", runtime["llm_fallbacks"][0]["llm_model"])
        self.assertEqual("backup-chat", runtime["llm_fallback"]["llm_model"])
        self.assertEqual(1, len(runtime["rerank_fallbacks"]))
        self.assertEqual("backup-rerank", runtime["rerank_fallbacks"][0]["rerank_model"])


if __name__ == "__main__":
    unittest.main()
