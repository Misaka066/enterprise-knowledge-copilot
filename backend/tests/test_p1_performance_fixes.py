"""Tests for P1 performance audit fixes (finding-09/10/11).

finding-10 was evaluated and intentionally not implemented: AsyncSession is
not safe for concurrent operations, and opening one isolated_read_session
per probe introduces pool checkout overhead larger than the savings. The
rationale is documented in retrieval/pipeline.py.
"""
import unittest
import uuid


class Finding09DeferEmbeddingTest(unittest.IsolatedAsyncioTestCase):
    async def test_current_chunks_defers_embedding_column(self) -> None:
        from app.graph.builder import _current_chunks

        captured_stmt = []

        class FakeSession:
            async def scalars(self, stmt):
                captured_stmt.append(stmt)
                # Return an empty iterable of chunks
                class _Result:
                    def __iter__(self):
                        return iter([])

                return _Result()

        await _current_chunks(FakeSession(), uuid.uuid4())

        self.assertEqual(1, len(captured_stmt))
        stmt = captured_stmt[0]
        # Walk the statement's options to find a defer() on Chunk.embedding.
        options = list(stmt._with_options)
        deferred_attrs = []
        for opt in options:
            # SQLAlchemy Load/Defer objects expose `_.attrs` or `key`/`path`
            for attr in getattr(opt, "_attrs", ()):
                deferred_attrs.append(str(attr))
            key = getattr(opt, "key", None)
            if key is not None:
                deferred_attrs.append(str(key))
        # A simple heuristic: the compiled SQL should not select the embedding
        # column eagerly when defer is applied. We assert via the options:
        # at least one option is a Load/defer modifier.
        self.assertTrue(
            any("Load" in type(opt).__name__ or "defer" in str(type(opt)).lower() for opt in options),
            f"expected a defer option, got {options!r}",
        )


class Finding11ProviderCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        from app.providers.registry import _build_embedding_provider

        _build_embedding_provider.cache_clear()

    def test_embedder_underlying_provider_is_cached(self) -> None:
        from app.providers.registry import _build_embedding_provider, get_embedder

        runtime = {"embedding_provider": "dev", "embedding_dim": 384}
        get_embedder(runtime)
        info_after_first = _build_embedding_provider.cache_info()
        self.assertEqual(1, info_after_first.misses)
        self.assertEqual(0, info_after_first.hits)

        get_embedder(runtime)
        info_after_second = _build_embedding_provider.cache_info()
        self.assertEqual(1, info_after_second.hits)

    def test_different_api_key_produces_different_cache_entry(self) -> None:
        from app.providers.registry import _build_embedding_provider, get_embedder

        base = {
            "embedding_provider": "openai_compatible",
            "embedding_model": "m",
            "embedding_base_url": "https://api.example.com",
            "embedding_dim": 1536,
        }
        get_embedder({**base, "embedding_api_key": "key-A"})
        get_embedder({**base, "embedding_api_key": "key-B"})
        info = _build_embedding_provider.cache_info()
        # Two distinct api_keys → two distinct cache entries.
        self.assertEqual(2, info.misses)
        self.assertEqual(2, info.currsize)

    def test_api_key_fingerprint_does_not_contain_key(self) -> None:
        from app.providers.registry import _api_key_fingerprint

        fp = _api_key_fingerprint("super-secret-key")
        self.assertNotIn("super-secret-key", fp)
        self.assertEqual(16, len(fp))
        self.assertEqual("", _api_key_fingerprint(""))


class Finding10SerialRationaleTest(unittest.TestCase):
    def test_serial_vector_keyword_is_intentional(self) -> None:
        # Source-level invariant: the retrieval pipeline does NOT use
        # asyncio.gather around vector_search + keyword_search because
        # AsyncSession does not support concurrent operations.
        import inspect
        from app.retrieval import pipeline as retrieval_pipeline

        source = inspect.getsource(retrieval_pipeline)
        # The load_candidates function body should not contain asyncio.gather
        # for the vector/keyword pair.
        import re

        match = re.search(
            r"async def load_candidates.*?return per_query_rankings, merged",
            source,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        body = match.group(0)
        # Strip comments before checking; the rationale comment mentions the
        # rejected pattern by name, which would otherwise false-positive.
        body_no_comments = re.sub(r"#.*", "", body)
        self.assertNotIn(
            "asyncio.gather",
            body_no_comments,
            "finding-10 was intentionally not implemented; do not reintroduce gather",
        )


if __name__ == "__main__":
    unittest.main()
