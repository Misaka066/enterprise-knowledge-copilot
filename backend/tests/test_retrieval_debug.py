import unittest
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.retrieval_debug import retrieval_debug
from app.deps import AuthContext
from app.observability.budget import (
    EmbeddingConnectionNotConfiguredError,
    EmbeddingModelUnavailableError,
    EmbeddingPriceNotApprovedError,
)
from app.observability.cost_context import current_cost_attribution
from app.schemas.retrieval import RetrievalDebugRequest
from app.services.provider_connection_service import (
    ProviderConnectionConfigurationError,
    ProviderCredentialError,
)


class RetrievalDebugTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _context(*, is_demo: bool = False) -> AuthContext:
        return AuthContext(
            user=SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=is_demo),
            demo_session_id=str(uuid.uuid4()) if is_demo else None,
            expires_at=datetime.now(timezone.utc),
        )

    async def test_omitted_top_k_allows_runtime_settings_default(self):
        kb_id = uuid.uuid4()
        payload = RetrievalDebugRequest(query="差旅报销")

        with (
            patch(
                "app.api.v1.retrieval_debug.require_kb_ai_consume",
                new=AsyncMock(),
            ),
            patch("app.api.v1.retrieval_debug.preflight_user_budget", new=AsyncMock()),
            patch("app.api.v1.retrieval_debug.retrieve", new=AsyncMock(return_value=[])) as retrieve,
        ):
            await retrieval_debug(kb_id, payload, context=self._context(), db=SimpleNamespace())

        retrieve.assert_awaited_once()
        self.assertIsNone(retrieve.await_args.kwargs["top_k"])

    async def test_permission_transaction_closes_before_retrieval(self):
        kb_id = uuid.uuid4()
        payload = RetrievalDebugRequest(query="差旅报销")
        db = AsyncMock(spec=AsyncSession)
        db.get.return_value = SimpleNamespace(workspace_id=uuid.uuid4())
        db.in_transaction.return_value = True
        events: list[str] = []

        async def commit() -> None:
            events.append("commit")
            db.in_transaction.return_value = False

        async def retrieve(*args, **kwargs):
            events.append("retrieve")
            return []

        db.commit.side_effect = commit
        with (
            patch(
                "app.api.v1.retrieval_debug.require_kb_ai_consume",
                new=AsyncMock(),
            ),
            patch("app.api.v1.retrieval_debug.preflight_user_budget", new=AsyncMock()),
            patch(
                "app.api.v1.retrieval_debug.get_effective_settings",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.api.v1.retrieval_debug.resolve_workspace_runtime_settings",
                new=AsyncMock(return_value=({}, {"state": "primary"})),
            ),
            patch("app.api.v1.retrieval_debug.retrieve", new=retrieve),
        ):
            await retrieval_debug(kb_id, payload, context=self._context(), db=db)

        self.assertEqual(["commit", "retrieve"], events)

    async def test_demo_session_cannot_use_retrieval_debug(self):
        payload = RetrievalDebugRequest(query="VPN")
        permission = AsyncMock()
        retrieve = AsyncMock()

        with (
            patch("app.api.v1.retrieval_debug.require_kb_ai_consume", new=permission),
            patch("app.api.v1.retrieval_debug.retrieve", new=retrieve),
        ):
            with self.assertRaises(HTTPException) as raised:
                await retrieval_debug(
                    uuid.uuid4(),
                    payload,
                    context=self._context(is_demo=True),
                    db=SimpleNamespace(),
                )

        self.assertEqual(403, raised.exception.status_code)
        self.assertEqual("demo_capability_denied", raised.exception.detail["code"])
        permission.assert_not_awaited()
        retrieve.assert_not_awaited()

    async def test_embedding_pricing_errors_are_actionable_422_responses(self):
        cases = (
            (
                EmbeddingConnectionNotConfiguredError("missing connection"),
                "embedding_connection_not_configured",
                "请先前往管理员设置配置并启用 Embedding Provider 连接。",
            ),
            (
                EmbeddingPriceNotApprovedError("missing price"),
                "embedding_price_not_approved",
                "请先在价格管理中为当前 Embedding 连接和模型批准价格。",
            ),
            (
                EmbeddingModelUnavailableError("model mismatch"),
                "embedding_model_unavailable",
                "当前 Embedding 模型与已批准价格不匹配，请在 Provider 连接与设置中选择可用模型。",
            ),
        )

        for error, expected_code, expected_message in cases:
            with self.subTest(expected_code=expected_code):
                with (
                    patch(
                        "app.api.v1.retrieval_debug.require_kb_ai_consume",
                        new=AsyncMock(),
                    ),
                    patch(
                        "app.api.v1.retrieval_debug.preflight_user_budget",
                        new=AsyncMock(),
                    ),
                    patch(
                        "app.api.v1.retrieval_debug.retrieve",
                        new=AsyncMock(side_effect=error),
                    ),
                ):
                    with self.assertRaises(HTTPException) as raised:
                        await retrieval_debug(
                            uuid.uuid4(),
                            RetrievalDebugRequest(query="差旅报销"),
                            context=self._context(),
                            db=SimpleNamespace(),
                        )

                self.assertEqual(422, raised.exception.status_code)
                self.assertEqual(
                    {"code": expected_code, "message": expected_message},
                    raised.exception.detail,
                )

    async def test_embedding_connection_resolution_error_is_structured(self):
        db = AsyncMock(spec=AsyncSession)
        db.get.return_value = SimpleNamespace(workspace_id=uuid.uuid4())
        db.in_transaction.return_value = True
        retrieve = AsyncMock()

        with (
            patch(
                "app.api.v1.retrieval_debug.require_kb_ai_consume",
                new=AsyncMock(),
            ),
            patch(
                "app.api.v1.retrieval_debug.preflight_user_budget",
                new=AsyncMock(),
            ),
            patch(
                "app.api.v1.retrieval_debug.get_effective_settings",
                new=AsyncMock(
                    side_effect=ProviderConnectionConfigurationError(
                        "provider_connection_not_ready", "embedding"
                    )
                ),
            ),
            patch("app.api.v1.retrieval_debug.retrieve", new=retrieve),
        ):
            with self.assertRaises(HTTPException) as raised:
                await retrieval_debug(
                    uuid.uuid4(),
                    RetrievalDebugRequest(query="差旅报销"),
                    context=self._context(),
                    db=db,
                )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual(
            "embedding_connection_not_configured",
            raised.exception.detail["code"],
        )
        self.assertNotIn("secret", str(raised.exception.detail))
        # Authentication reads end before preflight; the later configuration
        # failure still rolls its own read transaction back.
        db.commit.assert_awaited_once()
        db.rollback.assert_awaited_once()
        retrieve.assert_not_awaited()
        self.assertIsNone(current_cost_attribution().workspace_id)

    async def test_retrieval_pricing_error_resets_attribution_after_commit(self):
        db = AsyncMock(spec=AsyncSession)
        db.get.return_value = SimpleNamespace(workspace_id=uuid.uuid4())
        db.in_transaction.return_value = True

        async def commit() -> None:
            db.in_transaction.return_value = False

        db.commit.side_effect = commit
        retrieve = AsyncMock(
            side_effect=EmbeddingPriceNotApprovedError("missing price")
        )

        with (
            patch(
                "app.api.v1.retrieval_debug.require_kb_ai_consume",
                new=AsyncMock(),
            ),
            patch(
                "app.api.v1.retrieval_debug.preflight_user_budget",
                new=AsyncMock(),
            ),
            patch(
                "app.api.v1.retrieval_debug.get_effective_settings",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.api.v1.retrieval_debug.resolve_workspace_runtime_settings",
                new=AsyncMock(return_value=({}, {"state": "primary"})),
            ),
            patch("app.api.v1.retrieval_debug.retrieve", new=retrieve),
        ):
            with self.assertRaises(HTTPException) as raised:
                await retrieval_debug(
                    uuid.uuid4(),
                    RetrievalDebugRequest(query="差旅报销"),
                    context=self._context(),
                    db=db,
                )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual("embedding_price_not_approved", raised.exception.detail["code"])
        db.commit.assert_awaited_once()
        db.rollback.assert_not_awaited()
        retrieve.assert_awaited_once()
        self.assertIsNone(current_cost_attribution().workspace_id)

    async def test_embedding_credential_error_is_structured(self):
        db = AsyncMock(spec=AsyncSession)
        db.get.return_value = SimpleNamespace(workspace_id=uuid.uuid4())
        db.in_transaction.return_value = True

        with (
            patch(
                "app.api.v1.retrieval_debug.require_kb_ai_consume",
                new=AsyncMock(),
            ),
            patch(
                "app.api.v1.retrieval_debug.preflight_user_budget",
                new=AsyncMock(),
            ),
            patch(
                "app.api.v1.retrieval_debug.get_effective_settings",
                new=AsyncMock(
                    side_effect=ProviderCredentialError(
                        "provider_credentials_unavailable", capability="embedding"
                    )
                ),
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                await retrieval_debug(
                    uuid.uuid4(),
                    RetrievalDebugRequest(query="差旅报销"),
                    context=self._context(),
                    db=db,
                )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual(
            {
                "code": "embedding_connection_not_configured",
                "message": "请先前往管理员设置配置并启用 Embedding Provider 连接。",
            },
            raised.exception.detail,
        )
        self.assertNotIn("provider_credentials_unavailable", str(raised.exception.detail))
        db.rollback.assert_awaited_once()
