import json
import unittest
import uuid
from pathlib import Path

from app.retrieval.fusion import rrf_fusion
from app.retrieval.vector_search import Candidate


FIXTURE = Path(__file__).parents[1] / "evals" / "retrieval_quality_v1.json"


def candidate(item: dict, *, score_field: str) -> Candidate:
    score = float(item[score_field])
    return Candidate(
        chunk_id=uuid.UUID(item["chunk_id"]),
        document_id=uuid.uuid5(uuid.NAMESPACE_URL, f"document:{item['chunk_id']}"),
        document_version_id=uuid.uuid5(uuid.NAMESPACE_URL, f"version:{item['chunk_id']}"),
        knowledge_base_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        seq=0,
        content=item["content"],
        heading_path=item["heading_path"],
        page_from=1,
        page_to=1,
        score=score,
        vector_score=score if score_field == "vector_score" else 0.0,
        keyword_score=score if score_field == "keyword_score" else 0.0,
    )


class RetrievalFusionTest(unittest.TestCase):
    def test_rrf_orders_fixture_candidates(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))

        for case in fixture["cases"]:
            with self.subTest(query=case["query"]):
                rows = case["candidates"]
                vector = [
                    candidate(item, score_field="vector_score")
                    for item in sorted(rows, key=lambda item: item["vector_rank"])
                ]
                keyword = [
                    candidate(item, score_field="keyword_score")
                    for item in sorted(rows, key=lambda item: item["keyword_rank"])
                ]
                ranked = rrf_fusion(vector, keyword, k=60, top_k=2)
                if case.get("expected_outcome") == "refusal":
                    self.assertNotIn("target_text", case)
                    self.assertTrue(ranked)
                    self.assertTrue(
                        all("VPN 可以报销" not in item.content for item in ranked)
                    )
                    continue
                target_rows = [item for item in rows if item["content"] == case["target_text"]]

                self.assertEqual(1, len(target_rows))
                self.assertEqual(case["target_text"], ranked[0].content)



def scored(name: str, *, vector: float = 0.0, keyword: float = 0.0) -> Candidate:
    chunk_id = uuid.uuid5(uuid.NAMESPACE_URL, f"chunk:{name}")
    return Candidate(
        chunk_id=chunk_id,
        document_id=chunk_id,
        document_version_id=chunk_id,
        knowledge_base_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        seq=0,
        content=name,
        heading_path="",
        page_from=None,
        page_to=None,
        score=vector or keyword,
        vector_score=vector,
        keyword_score=keyword,
    )


class ConvexFusionTest(unittest.TestCase):
    """Batch 4 group F: the vector route's clear first hit survives fusion."""

    def setUp(self) -> None:
        # "answer" is the vector route's clear first hit and has no keyword
        # match; the "common" chunks sit lower in both routes because they
        # share the question's everyday words.
        self.vector = [scored("answer", vector=0.82)] + [
            scored(f"common-{i}", vector=0.60 - i * 0.01) for i in range(8)
        ]
        self.keyword = [scored(f"common-{i}", keyword=0.30 - i * 0.02) for i in range(8)]

    def test_rrf_lets_chunks_in_both_routes_outrank_the_vector_first_hit(self) -> None:
        ranked = rrf_fusion(self.vector, self.keyword, k=60, top_k=8)
        self.assertNotIn("answer", [item.content for item in ranked])

    def test_convex_keeps_the_vector_first_hit_on_top(self) -> None:
        ranked = rrf_fusion(self.vector, self.keyword, k=60, top_k=8, method="convex", vector_alpha=0.7)
        self.assertEqual("answer", ranked[0].content)
        self.assertAlmostEqual(0.7, ranked[0].fusion_score)

    def test_convex_normalizes_each_route_within_the_query(self) -> None:
        vector = [scored("a", vector=0.9), scored("b", vector=0.5)]
        keyword = [scored("b", keyword=12.0), scored("a", keyword=2.0)]
        ranked = rrf_fusion(vector, keyword, k=60, top_k=2, method="convex", vector_alpha=0.6)
        scores = {item.content: item.fusion_score for item in ranked}
        self.assertAlmostEqual(0.6, scores["a"])
        self.assertAlmostEqual(0.4, scores["b"])

    def test_convex_gives_full_weight_when_a_route_has_one_score(self) -> None:
        ranked = rrf_fusion([scored("a", vector=0.4)], [], k=60, top_k=1, method="convex", vector_alpha=0.7)
        self.assertAlmostEqual(0.7, ranked[0].fusion_score)


    def test_convex_ties_keep_the_route_order(self) -> None:
        tied = [scored(name, vector=0.9) for name in ("third", "first", "second")]
        ranked = rrf_fusion(tied, [], k=60, top_k=3, method="convex", vector_alpha=0.7)
        self.assertEqual(["third", "first", "second"], [c.content for c in ranked])


class FusionSettingsTest(unittest.TestCase):
    def test_defaults_to_convex(self) -> None:
        from app.services.settings_service import _normalize

        normalized = _normalize({})
        self.assertEqual("convex", normalized["fusion_method"])
        self.assertEqual(0.7, normalized["fusion_vector_alpha"])

    def test_invalid_values_fall_back_or_clamp(self) -> None:
        from app.services.settings_service import _normalize

        normalized = _normalize({"fusion_method": "weighted", "fusion_vector_alpha": 3})
        self.assertEqual("convex", normalized["fusion_method"])
        self.assertEqual(1.0, normalized["fusion_vector_alpha"])
        self.assertEqual("rrf", _normalize({"fusion_method": "rrf"})["fusion_method"])


if __name__ == "__main__":
    unittest.main()
