"""锚点截断与 BM25 稀有词补召回回归测试。"""
import uuid
from unittest.mock import AsyncMock, Mock

import pytest

from app.models.chunk import Chunk
from app.retrieval.keyword_search import _bm25_section_search
from app.retrieval.segmentation import extract_exact_identifiers, lexical_query_tokens


def test_extract_exact_identifiers_ignores_template_and_keeps_first_spelling():
    ticket = (
        "工单编号：TICKET-123\n<!-- HIDDEN_00 -->\n- [x] CHECK-99\n"
        "请问 ERR_619、SSL-VPN 和 FIN-2026-09；另见 err_619、sSl-vPn。"
    )
    assert extract_exact_identifiers(ticket) == ["ERR_619", "SSL-VPN", "FIN-2026-09"]


def test_anchor_and_identifier_tokens_survive_long_ticket():
    prose = (
        "customer support team received another report after multiple users tried opening "
        "their account dashboard using different browsers devices settings while working "
        "from home yesterday morning before meetings started several colleagues also "
        "noticed frequent connection delays during normal office hours despite restarting "
        "both systems twice 网络 登录 报错"
    )
    assert len(lexical_query_tokens(prose)) > 40
    tokens = lexical_query_tokens(
        f"{prose} FIN-2026-09", extra_anchors=["ERR_619", "Orion-VPN"]
    )[:32]
    assert tokens[:5] == ["err_619", "err", "619", "orion", "vpn"]
    assert tokens[5:8] == ["fin", "2026", "09"]
    # 所有词元必须可安全直接拼入 PostgreSQL to_tsquery('simple', ...)，不含连字符或点号。
    assert all("-" not in tok and "." not in tok for tok in tokens)


def _row(content: str, score: float):
    chunk = Chunk(
        id=uuid.uuid4(), document_id=uuid.uuid4(), document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(), content=content, seq=0, heading_path="Support",
    )
    return chunk, score, "Manual"


@pytest.mark.asyncio
async def test_uncapped_recall_only_executes_recall_and_stats():
    row = _row("network", 0.5)
    db = AsyncMock()
    db.execute.side_effect = [Mock(all=lambda: [row]), Mock(one=lambda: (100, 8, 95))]
    results = await _bm25_section_search(db, "network", None, 5)
    assert db.execute.await_count == 2
    assert [item.chunk_id for item in results] == [row[0].id]


@pytest.mark.asyncio
@pytest.mark.parametrize("section_weight,doc_weight", [(0.35, 0.0), (0.0, 0.12)])
async def test_bm25_keeps_corrected_terms_when_source_offsets_overlap(section_weight, doc_weight):
    left = _row("baseline overlap", 0.5)
    edited = _row("critical fix", 0.5)
    left[0].char_start, left[0].char_end = 0, 16
    edited[0].char_start, edited[0].char_end = 8, 32
    edited[0].document_version_id = left[0].document_version_id
    edited[0].block_metadata = {"correction": {"applied": True}}
    db = AsyncMock()
    db.execute.side_effect = [Mock(all=lambda: [left, edited]), Mock(one=lambda: (100, 8, 1))]

    results = await _bm25_section_search(
        db, "critical", None, 5, section_weight=section_weight, doc_weight=doc_weight
    )

    # The unedited chunk receives its sibling's rare term only via aggregation.
    assert results[0].chunk_id == edited[0].id
    assert results[1].chunk_id == left[0].id
    assert results[1].keyword_score > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("use_anchor", [False, True])
async def test_capped_recall_rescues_rare_chunk_before_bm25_scoring(use_anchor):
    query = "network connection reset outage badge portal absent ERR_619"
    anchors = ["network"] if use_anchor else None
    dfs = {
        "network": 980, "connection": 990, "reset": 5, "outage": 4, "badge": 3,
        "portal": 2, "absent": 0, "err_619": 1, "err": 50, "619": 51,
    }
    tokens = lexical_query_tokens(query, extra_anchors=anchors)
    stats_row = (1000, 8, *(dfs[token] for token in tokens))
    common = [_row("network connection", 0.9) for _ in range(80)]
    shared = _row("network connection portal", 0.9)
    common[0] = shared
    rare = _row("ERR_619", 0.1)
    db = AsyncMock()
    db.execute.side_effect = [
        Mock(all=lambda: common), Mock(one=lambda: stats_row), Mock(all=lambda: [shared, rare]),
    ]
    kb_ids, preview_ids = [uuid.uuid4()], [uuid.uuid4()]
    results = await _bm25_section_search(
        db, query, kb_ids, 5, preview_version_ids=preview_ids, extra_anchors=anchors
    )

    assert db.execute.await_count == 3
    params = db.execute.await_args.args[0].compile().params.values()
    rarest = ["err_619", "portal", "badge", "outage"]
    expected = ["network", *rarest] if use_anchor else [*rarest, "reset"]
    assert " | ".join(expected) in params
    assert 60 in params and kb_ids in params and preview_ids in params
    assert [item.chunk_id for item in results[:2]] == [rare[0].id, shared[0].id]
    assert len({item.chunk_id for item in results}) == 5
