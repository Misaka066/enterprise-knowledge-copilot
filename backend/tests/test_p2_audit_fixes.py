"""Tests for the P2 audit fixes (finding-16/17/19/20/21).

Each test names the finding it covers so regression failures point directly
at the relevant audit entry.
"""
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.config import settings
from app.services.provider_connection_service import ProviderCredentialVault


class Finding16DebugKeySeparationTest(unittest.TestCase):
    def test_debug_fallback_does_not_derive_from_jwt_secret(self) -> None:
        # Encryption key must be independent of jwt_secret. If it were derived
        # from jwt_secret, anyone holding a JWT could reverse the derivation
        # and decrypt stored provider credentials.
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
            # decrypt vault_a's ciphertext — the fallback is NOT bound to
            # jwt_secret. Production requires an explicit key (separately
            # enforced by Settings.validate_production_safety).
            self.assertEqual("sk-probe", vault_b.open(ciphertext_a))


class Finding17ReparseErrorMessageTest(unittest.IsolatedAsyncioTestCase):
    async def test_reparse_returns_static_message_instead_of_internal_value_error(self) -> None:
        from app.api.v1.documents import reparse
        from app.schemas.document import ReparseRequest

        document = SimpleNamespace(
            id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
        )
        db = AsyncMock()
        db.get = AsyncMock(return_value=document)
        user = SimpleNamespace(id=uuid.uuid4(), role="admin")

        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            patch("app.api.v1.documents.preflight_user_budget", new=AsyncMock()),
            patch(
                "app.api.v1.documents.document_service.reparse_document",
                new=AsyncMock(
                    side_effect=ValueError("internal SQL: syntax error near 'FROM'")
                ),
            ),
        ):
            with self.assertRaises(HTTPException) as caught:
                await reparse(
                    document.id,
                    ReparseRequest(parser_profile="auto"),
                    user=user,
                    db=db,
                )

        self.assertEqual(400, caught.exception.status_code)
        # The internal error text must NOT be echoed.
        self.assertNotIn("syntax error", caught.exception.detail)
        self.assertNotIn("FROM", caught.exception.detail)


class Finding19IlikeInputCapTest(unittest.TestCase):
    def _q_max_length(self, func) -> int | None:
        """Extract max_length from an Annotated[str, Query(max_length=...)] param."""
        import inspect
        import typing

        from annotated_types import MaxLen
        from fastapi.params import Query as FastAPIQuery

        sig = inspect.signature(func)
        annotation = sig.parameters["q"].annotation
        for meta in typing.get_args(annotation)[1:]:
            if isinstance(meta, FastAPIQuery):
                for inner in getattr(meta, "metadata", []) or []:
                    if isinstance(inner, MaxLen):
                        return inner.max_length
        return None

    def test_kb_list_q_max_length_enforced_by_schema(self) -> None:
        from app.api.v1.knowledge_bases import list_kbs

        self.assertEqual(200, self._q_max_length(list_kbs))

    def test_agent_runs_q_max_length_enforced_by_schema(self) -> None:
        from app.api.v1.agent_runs import list_agent_runs

        self.assertEqual(200, self._q_max_length(list_agent_runs))


class Finding20MineruWarningsTypeTest(unittest.TestCase):
    def test_string_warnings_not_iterated_as_characters(self) -> None:
        from app.ingestion.mineru_client import _normalize

        payload = {
            "result": {
                "blocks": [
                    {"text": "Hello", "type": "text", "page": 1},
                ],
                "page_count": 1,
                "engine": "mineru",
                "warnings": "low quality page",  # bare string, not a list
            }
        }
        result = _normalize(payload, filename="doc.pdf")
        # Must be a single-element list, NOT ['l','o','w',' ','q',...].
        self.assertEqual(["low quality page"], result.parsed.warnings)

    def test_list_warnings_pass_through(self) -> None:
        from app.ingestion.mineru_client import _normalize

        payload = {
            "result": {
                "blocks": [{"text": "Hi", "type": "text", "page": 1}],
                "page_count": 1,
                "warnings": ["a", "b"],
            }
        }
        result = _normalize(payload, filename="doc.pdf")
        self.assertEqual(["a", "b"], result.parsed.warnings)

    def test_missing_warnings_defaults_to_empty(self) -> None:
        from app.ingestion.mineru_client import _normalize

        payload = {
            "result": {
                "blocks": [{"text": "Hi", "type": "text", "page": 1}],
                "page_count": 1,
            }
        }
        result = _normalize(payload, filename="doc.pdf")
        self.assertEqual([], result.parsed.warnings)


class Finding21LeaseGuardTest(unittest.TestCase):
    def test_assert_replaced_with_explicit_guard(self) -> None:
        # Verify the source no longer uses bare assert for the lease invariant.
        import inspect
        from app.services import chat_turn_coordinator

        source = inspect.getsource(chat_turn_coordinator)
        # The exact line `assert distributed_lease is not None` must be gone.
        self.assertNotIn("assert distributed_lease is not None", source)
        # And the explicit guard must be present.
        self.assertIn("if distributed_lease is None:", source)
        self.assertIn("lease_lost.set()", source)


class Finding18MassAssignmentTest(unittest.IsolatedAsyncioTestCase):
    async def test_update_uses_explicit_field_assignment_not_setattr(self) -> None:
        # Verify the source pattern: no `for key, value in values.items():
        # setattr(connection, key, ...)` loop. That pattern lets future schema
        # fields bypass state machine guards.
        import inspect
        from app.services import provider_connection_service

        source = inspect.getsource(provider_connection_service.update_provider_connection)
        self.assertNotIn("setattr(connection,", source)
        # And the explicit allowlist must be present.
        for marker in (
            'if "name" in values:',
            'if "base_url" in values:',
            'if "capabilities" in values:',
            'if "catalog_provider_id" in values:',
        ):
            self.assertIn(marker, source)

    async def test_update_does_not_write_status_or_credential_fields(self) -> None:
        # Even if a future ProviderConnectionUpdate added a `status` field,
        # the explicit allowlist in update_provider_connection must not write it.
        from app.services.provider_connection_service import update_provider_connection

        connection = SimpleNamespace(
            is_read_only=False,
            kind="openai_compatible",
            name="Original",
            base_url="https://old.example.com",
            capabilities=["llm"],
            catalog_provider_id=None,
            status="ready",
            credential_ciphertext="encrypted",
            api_key_hint="1234",
            model_discovery_status="ready",
            model_discovery_message="ok",
        )
        db = AsyncMock()
        payload = SimpleNamespace(
            model_dump=lambda exclude_unset: {
                # A hypothetical future schema field that should NOT pass through.
                "status": "untested",
                "credential_ciphertext": "hacker-controlled",
                "name": "Updated",
            }
        )

        result = await update_provider_connection(db, connection, payload)

        # Explicit allowlist only wrote `name`. status was reset by the
        # function itself (to 'untested'), not by the payload value.
        self.assertEqual("Updated", result.name)
        self.assertEqual("untested", result.status)
        # The payload's `credential_ciphertext` field was ignored.
        self.assertEqual("encrypted", result.credential_ciphertext)
        self.assertEqual("1234", result.api_key_hint)


if __name__ == "__main__":
    unittest.main()
