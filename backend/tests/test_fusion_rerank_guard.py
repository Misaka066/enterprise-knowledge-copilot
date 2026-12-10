from unittest.mock import AsyncMock, patch

import pytest

from app.retrieval.fusion import rrf_fusion
from app.retrieval.rerank import rerank_candidates
from tests.test_retrieval_fusion import scored


def calibrated(vector, keyword):
    return rrf_fusion(
        vector, keyword, k=60, top_k=6, method="convex", vector_alpha=0.7,
        keyword_norm="saturated", vector_confidence_floor=0.45, bm25_exclusive_boost_floor=6.0,
    )


def test_top_six_keeps_vector_winner_and_rescues_exclusive_identifier():
    vectors = [scored("guide", vector=0.82)] + [
        scored(f"related-{i}", vector=0.68 - i * 0.01) for i in range(6)
    ] + [scored("tail", vector=0.35)]

    ranked = calibrated(vectors, [scored("ERR_619", keyword=12.0)])

    assert [c.content for c in ranked[:2]] == ["guide", "ERR_619"]
    assert [c.fusion_score for c in ranked[:2]] == pytest.approx([0.70, 0.55])
    assert all(0.30 < c.fusion_score < 0.50 for c in ranked[2:])


def test_dual_hit_uses_normal_lexical_weight():
    ranked = calibrated(
        [scored("guide", vector=0.82), scored("tail", vector=0.40)],
        [scored("guide", keyword=12.0), scored("ERR_619", keyword=10.0)],
    )
    assert ranked[0].content == "guide"
    assert ranked[0].fusion_score == pytest.approx(1.0)


def test_weak_common_word_does_not_get_exclusive_boost():
    ranked = calibrated(
        [scored("guide", vector=0.82), scored("related", vector=0.60), scored("tail", vector=0.36)],
        [scored("common", keyword=1.5)],
    )
    assert [c.content for c in ranked[:3]] == ["guide", "related", "common"]
    assert ranked[2].fusion_score == pytest.approx(0.30)


def test_exclusive_identifier_beats_weak_vector_route():
    ranked = calibrated(
        [scored("guide", vector=0.25), scored("related", vector=0.20)],
        [scored("ERR_619", keyword=12.0)],
    )
    assert [c.content for c in ranked[:2]] == ["ERR_619", "guide"]
    assert [c.fusion_score for c in ranked[:2]] == pytest.approx([0.55, 0.70 * 0.25 / 0.45])


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "scores", "winner", "raw_score"), [
    ("replace", [0.89, 0.50, 0.90], "appendix", 0.90),
    # The reranker narrowly prefers the fusion third over the exact identifier.
    ("rrf_blend", [0.89, 0.50, 0.90], "ERR_619", 0.89),
    # Moving the guide to first and the identifier to last changes the winner.
    ("rrf_blend", [0.10, 0.90, 0.80], "guide", 0.90),
])
async def test_rerank_winner_retains_raw_score(mode, scores, winner, raw_score):
    candidates = [scored(name) for name in ("ERR_619", "guide", "appendix")]
    provider = AsyncMock()
    provider.rerank.return_value = scores
    with patch("app.retrieval.rerank.get_reranker", return_value=provider):
        ranked = await rerank_candidates("ERR_619", candidates, fusion_mode=mode, top_k=1)

    assert [(c.content, c.rerank_score) for c in ranked] == [(winner, raw_score)]
