import unittest

from app.providers.dialect import (
    PROVIDER_DIALECTS,
    ProviderProbeError,
    build_provider_probe,
    connection_kind_for_runtime,
    parse_provider_probe,
    runtime_provider_for_kind,
    validate_provider_capabilities,
)


ALL_CAPABILITIES = {"llm", "embedding", "rerank", "vision", "ocr"}
EXPECTED_RUNTIMES = {
    "openai_compatible": {
        "llm": "openai",
        "embedding": "openai",
        "rerank": "api",
        "vision": "openai",
        "ocr": "openai",
    },
    "ark_multimodal": {"embedding": "ark_multimodal"},
    "ollama": {"llm": "ollama", "embedding": "ollama"},
    "cohere": {"rerank": "cohere"},
    "local_bge": {"embedding": "local_bge", "rerank": "local_bge"},
    "dev": {
        "llm": "dev",
        "embedding": "dev",
        "rerank": "dev",
        "vision": "dev",
        "ocr": "dev",
    },
}


class ProviderDialectTest(unittest.TestCase):
    def test_every_kind_capability_combination_uses_one_registry(self) -> None:
        self.assertEqual(set(EXPECTED_RUNTIMES), set(PROVIDER_DIALECTS))
        for kind, expected in EXPECTED_RUNTIMES.items():
            with self.subTest(kind=kind, capability="allowed_set"):
                validate_provider_capabilities(kind, list(expected))
                self.assertEqual(set(expected), set(PROVIDER_DIALECTS[kind].capabilities))
            for capability in ALL_CAPABILITIES:
                with self.subTest(kind=kind, capability=capability):
                    if capability in expected:
                        self.assertEqual(
                            expected[capability],
                            runtime_provider_for_kind(kind, capability),
                        )
                    else:
                        with self.assertRaisesRegex(
                            ValueError, "provider_capability_unavailable"
                        ):
                            runtime_provider_for_kind(kind, capability)

        self.assertEqual(
            "ark_multimodal",
            connection_kind_for_runtime("ark_multimodal", "embedding"),
        )

    def test_metadata_probe_request_and_response_cover_every_kind(self) -> None:
        for kind, dialect in PROVIDER_DIALECTS.items():
            with self.subTest(kind=kind):
                request = build_provider_probe(
                    kind=kind,
                    mode="metadata",
                    base_url="https://provider.example/v1",
                    capability=None,
                    model=None,
                    embedding_dim=None,
                )
                self.assertEqual("GET", request.method)
                self.assertEqual(dialect.metadata_suffix, request.suffix)
                data = (
                    {"models": [{"name": "model-v1"}]}
                    if kind == "ollama"
                    else {"data": [{"id": "model-v1"}]}
                )
                outcome = parse_provider_probe(
                    kind=kind,
                    mode="metadata",
                    capability=None,
                    model=None,
                    embedding_dim=None,
                    data=data,
                    existing_models=[],
                )
                self.assertEqual("ready", outcome.status)
                self.assertEqual(["model-v1"], outcome.models)

    def test_openai_embedding_live_probe_validates_dimension(self) -> None:
        request = build_provider_probe(
            kind="openai_compatible",
            mode="live",
            base_url="https://provider.example/v1",
            capability="embedding",
            model="embed-v1",
            embedding_dim=3,
        )
        self.assertEqual("POST", request.method)
        self.assertEqual("/embeddings", request.suffix)

        outcome = parse_provider_probe(
            kind="openai_compatible",
            mode="live",
            capability="embedding",
            model="embed-v1",
            embedding_dim=3,
            data={"data": [{"embedding": [0.1, 0.2, 0.3]}]},
            existing_models=[],
        )
        self.assertEqual("ready", outcome.status)
        self.assertEqual(["embed-v1"], outcome.models)

    def test_ollama_live_probes_use_native_request_and_response_dialect(self) -> None:
        llm_request = build_provider_probe(
            kind="ollama",
            mode="live",
            base_url="http://ollama:11434",
            capability="llm",
            model="llama3",
            embedding_dim=None,
        )
        self.assertEqual("/api/chat", llm_request.suffix)
        self.assertEqual({"num_predict": 1}, llm_request.payload["options"])
        llm_outcome = parse_provider_probe(
            kind="ollama",
            mode="live",
            capability="llm",
            model="llama3",
            embedding_dim=None,
            data={"message": {"content": "pong"}},
            existing_models=[],
        )
        self.assertEqual("ready", llm_outcome.status)

        embedding_request = build_provider_probe(
            kind="ollama",
            mode="live",
            base_url="http://ollama:11434",
            capability="embedding",
            model="nomic-embed-text",
            embedding_dim=3,
        )
        self.assertEqual("/api/embeddings", embedding_request.suffix)
        self.assertEqual("ping", embedding_request.payload["prompt"])
        embedding_outcome = parse_provider_probe(
            kind="ollama",
            mode="live",
            capability="embedding",
            model="nomic-embed-text",
            embedding_dim=3,
            data={"embedding": [0.1, 0.2, 0.3]},
            existing_models=[],
        )
        self.assertEqual("ready", embedding_outcome.status)

    def test_live_probe_requires_capability_and_model(self) -> None:
        with self.assertRaisesRegex(ProviderProbeError, "provider_live_test_required"):
            build_provider_probe(
                kind="openai_compatible",
                mode="live",
                base_url="https://provider.example/v1",
                capability=None,
                model=None,
                embedding_dim=None,
            )



class DashScopeRerankProbeTest(unittest.TestCase):
    def test_compatible_mode_gateway_probes_the_native_endpoint(self) -> None:
        from app.providers.dialect import parse_provider_probe

        request = build_provider_probe(
            kind="openai_compatible", mode="live", base_url="https://gateway.example/compatible-mode/v1",
            capability="rerank", model="qwen3.7-text-rerank", embedding_dim=None,
        )
        self.assertEqual("https://gateway.example/api/v1/services/rerank/text-rerank/text-rerank", request.url)
        self.assertEqual({"query": "ping", "documents": ["ping", "pong"]}, request.payload["input"])
        outcome = parse_provider_probe(
            kind="openai_compatible", mode="live", capability="rerank", model="qwen3.7-text-rerank",
            embedding_dim=None, existing_models=[],
            data={"output": {"results": [{"index": 0, "relevance_score": 0.9}]}},
        )
        self.assertEqual("ready", outcome.status)

    def test_other_gateways_keep_the_openai_route(self) -> None:
        request = build_provider_probe(
            kind="openai_compatible", mode="live", base_url="https://gateway.example/v1",
            capability="rerank", model="qwen3.7-text-rerank", embedding_dim=None,
        )
        self.assertIsNone(request.url)
        self.assertEqual("/rerank", request.suffix)


if __name__ == "__main__":
    unittest.main()
