import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.rag.agent.graph import _assess_retrieval
from app.retrieval.catalog import load_kb_lexical_catalog


def test_inflated_fusion_score_does_not_mask_weak_vectors():
    candidates = [
        SimpleNamespace(document_id=i, fusion_score=0.70, vector_score=0.22, keyword_score=0.0)
        for i in range(4)
    ]
    assert _assess_retrieval(candidates) == "ambiguous"


@pytest.mark.parametrize(
    "documents,vector,keyword,expected",
    [
        (1, 0.45, 0.5, "ambiguous"),
        (2, 0.45, 0.5, "sufficient"),
        (1, 0.80, 0.5, "sufficient"),
        (1, 0.45, 8.0, "sufficient"),
    ],
)
def test_document_coverage_and_raw_scores(documents, vector, keyword, expected):
    candidates = [
        SimpleNamespace(document_id=i % documents, vector_score=vector, keyword_score=keyword)
        for i in range(4)
    ]
    assert _assess_retrieval(candidates) == expected


@pytest.mark.parametrize("rerank,expected", [(0.14, "ambiguous"), (0.15, "sufficient")])
def test_positive_rerank_takes_precedence(rerank, expected):
    candidates = [
        SimpleNamespace(document_id=0, vector_score=0.80, rerank_score=score)
        for score in (0.0, rerank, 0.0)
    ]
    assert _assess_retrieval(candidates) == expected


@pytest.mark.parametrize("score,expected", [(0.01, "ambiguous"), (0.8, "sufficient")])
def test_legacy_score_only_candidates(score, expected):
    assert _assess_retrieval([SimpleNamespace(score=score) for _ in range(4)]) == expected


@pytest.mark.asyncio
async def test_query_prioritizes_late_document_before_catalog_budgets():
    target = "Z99_VPN_ERR619_Guide.md"
    names = [f"A{i:02d}.md" for i in range(59)] + [target]
    rows = [(uuid.uuid4(), name, "Overview") for name in names]
    db = Mock(spec=AsyncSession)
    db.execute.return_value = Mock()
    db.execute.return_value.all.return_value = rows
    kb_ids = [uuid.uuid4()]

    default_catalog = await load_kb_lexical_catalog(db, kb_ids, query=None)
    assert [entry["document"] for entry in default_catalog] == names[:40]

    query = "VPN ERR_619 故障"
    ranked = await load_kb_lexical_catalog(db, kb_ids, query=query)
    assert [entry["document"] for entry in ranked] == [target, *names[:39]]

    compact = await load_kb_lexical_catalog(db, kb_ids, query=query, max_chars=60)
    assert [entry["document"] for entry in compact] == [target]
