import unittest
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.observability.budget import ModelPricingConfigurationError, resolve_runtime_pricing
from app.schemas.model_price import ManualModelPriceCreate
from app.services.model_price_service import (
    ModelPriceError,
    _validate_public_catalog_url,
    approve_quote,
    create_manual_quote,
    quote_to_runtime,
    sync_models_dev_candidates,
)


class PriceSession:
    def __init__(self, connection) -> None:
        self.connection = connection
        self.added = []

    async def get(self, model, key):
        return self.connection if key == self.connection.id else None

    async def scalar(self, statement):
        return None

    def add(self, item):
        self.added.append(item)
        if getattr(item, "id", None) is None:
            item.id = uuid.uuid4()
        if getattr(item, "created_at", None) is None:
            item.created_at = datetime.now(timezone.utc)
            item.updated_at = item.created_at

    async def flush(self):
        return None


class ModelPriceCatalogTest(unittest.IsolatedAsyncioTestCase):
    def test_public_catalog_rejects_non_https_and_private_targets(self) -> None:
        for url in ("http://models.dev/api.json", "https://127.0.0.1/prices"):
            with self.subTest(url=url), self.assertRaises(ModelPriceError):
                _validate_public_catalog_url(url)

    async def test_manual_cny_embedding_price_requires_approval_and_allows_zero_output(self) -> None:
        connection = SimpleNamespace(id=uuid.uuid4(), capabilities=["embedding"])
        db = PriceSession(connection)
        quote = await create_manual_quote(
            db,
            ManualModelPriceCreate(
                provider_connection_id=connection.id,
                model="ark-embedding",
                capability="embedding",
                source_currency="CNY",
                source_input_price=Decimal("0.7"),
                source_output_price=Decimal("0"),
                source_ref="官方价格页",
            ),
        )

        self.assertEqual("candidate", quote.status)
        await approve_quote(
            db,
            quote,
            actor_id=uuid.uuid4(),
            fx_rate_to_usd=Decimal("0.14"),
        )

        self.assertEqual("approved", quote.status)
        self.assertEqual(Decimal("0.098"), quote.input_price_usd)
        self.assertEqual(Decimal("0"), quote.output_price_usd)

    async def test_replacement_flushes_old_approval_before_activating_new_quote(self) -> None:
        connection_id = uuid.uuid4()
        old_quote = SimpleNamespace(id=uuid.uuid4(), status="approved")
        new_quote = SimpleNamespace(
            id=uuid.uuid4(),
            provider_connection_id=connection_id,
            model="model-a",
            capability="llm",
            status="candidate",
            source_currency="USD",
            source_input_price=Decimal("1"),
            source_output_price=Decimal("2"),
            source_request_price=None,
            source_cache_read_price=None,
            source_cache_write_price=None,
            billing_mode="per_token",
        )

        class Session:
            def __init__(self) -> None:
                self.scalar_calls = 0
                self.flush_states: list[tuple[str, str]] = []

            async def scalar(self, statement):
                self.scalar_calls += 1
                return connection_id if self.scalar_calls == 1 else old_quote

            async def flush(self):
                self.flush_states.append((old_quote.status, new_quote.status))

        db = Session()
        await approve_quote(
            db,
            new_quote,
            actor_id=uuid.uuid4(),
            fx_rate_to_usd=None,
        )

        self.assertEqual(
            [("superseded", "candidate"), ("superseded", "approved")],
            db.flush_states,
        )

    def test_runtime_requires_exact_approved_connection_model_and_capability(self) -> None:
        connection_id = uuid.uuid4()
        with self.assertRaises(ModelPricingConfigurationError):
            resolve_runtime_pricing(
                {
                    "llm_connection_id": str(connection_id),
                    "approved_price_quotes": {},
                },
                "openai",
                "model-a",
                "chat",
            )

        quote = SimpleNamespace(
            id=uuid.uuid4(),
            billing_mode="per_request",
            cost_basis="shadow_price",
            input_price_usd=None,
            output_price_usd=None,
            request_price_usd=Decimal("0.01"),
            cache_read_price_usd=None,
            cache_write_price_usd=None,
        )
        runtime = {
            "llm_connection_id": str(connection_id),
            "approved_price_quotes": {
                f"{connection_id}:llm:model-a": quote_to_runtime(quote)
            },
        }
        resolved = resolve_runtime_pricing(runtime, "openai", "model-a", "chat")
        self.assertEqual("per_request", resolved["billing_mode"])
        self.assertEqual(Decimal("0.0100000000"), resolved["request_price"])

    async def test_unchanged_catalog_quote_refreshes_last_observed_time(self) -> None:
        connection_id = uuid.uuid4()
        connection = SimpleNamespace(id=connection_id, catalog_provider_id="provider-a")
        quote = SimpleNamespace(source_updated_at=datetime(2020, 1, 1, tzinfo=timezone.utc))

        class Session:
            async def get(self, model, key):
                return connection

            async def scalar(self, statement):
                return quote

            async def flush(self):
                return None

            def add(self, item):
                raise AssertionError("unchanged quote must not create a duplicate")

        with (
            patch(
                "app.services.model_price_service._configured_models",
                new=AsyncMock(return_value={connection_id: {("llm", "model-a")}}),
            ),
            patch(
                "app.services.model_price_service._fetch_models_dev",
                new=AsyncMock(
                    return_value={
                        "provider-a": {
                            "models": {
                                "model-a": {"cost": {"input": 1, "output": 2}}
                            }
                        }
                    }
                ),
            ),
        ):
            result = await sync_models_dev_candidates(Session())

        self.assertEqual(1, result.unchanged_candidates)
        self.assertGreater(quote.source_updated_at, datetime(2020, 1, 1, tzinfo=timezone.utc))


if __name__ == "__main__":
    unittest.main()
