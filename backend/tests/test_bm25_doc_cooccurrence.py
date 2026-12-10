from dataclasses import replace
from uuid import UUID

import pytest

from app.retrieval.bm25 import (
    CorpusLexicalStats,
    LexicalCandidateRecord,
    score_candidates_with_section_bm25,
    score_term_counts,
)
from app.retrieval.vector_search import Candidate


def _record(
    chunk: int, version: int, heading: str, text: str, *, start: int = 0,
    filename: str = "", aliases: str = "",
) -> LexicalCandidateRecord:
    return LexicalCandidateRecord(
        Candidate(
            chunk_id=UUID(int=chunk), document_id=UUID(int=version),
            document_version_id=UUID(int=version), knowledge_base_id=UUID(int=1),
            seq=chunk, content=text, heading_path=heading, page_from=1, page_to=1,
            score=0.0, char_start=start, char_end=start + len(text),
        ),
        filename=filename, aliases=aliases,
    )


def test_sibling_sections_overtake_single_topic_distractor():
    records = [
        _record(1, 1, "VPN > 1.1 适用范围", "海外专线 接入"),
        _record(2, 1, "VPN > 1.2 报错处理", "err_619", start=20),
        _record(3, 2, "线路 > 国内接入", "海外专线 资费"),
    ]
    terms = ["海外", "专线", "err_619"]
    stats = CorpusLexicalStats(100, 12, {"海外": 15, "专线": 15, "err_619": 1})

    baseline = score_candidates_with_section_bm25(records, terms, stats, doc_weight=0.0)
    assert baseline[0].chunk_id.int == 3
    # 单块章节的旧分数只取决于自身，移除其余候选不会改变它。
    for hit in baseline:
        (alone,) = score_candidates_with_section_bm25([records[hit.chunk_id.int - 1]], terms, stats)
        assert hit.score == alone.score

    ranked = score_candidates_with_section_bm25(records, terms, stats, doc_weight=0.12)
    assert {hit.chunk_id.int for hit in ranked[:2]} == {1, 2}
    assert ranked[1].score > ranked[2].score


@pytest.mark.parametrize("kwargs", [{}, {"doc_weight": 0.0}])
def test_default_and_zero_match_exact_legacy_scores(kwargs):
    records = [
        _record(1, 1, "guide", "alpha alpha", filename="handbook", aliases="remote"),
        _record(2, 1, "guide", "beta", start=15, filename="handbook", aliases="remote"),
    ]
    terms = ["beta", "alpha", "remote", "guide"]
    stats = CorpusLexicalStats(90, 8, {"beta": 4, "alpha": 9, "remote": 12, "guide": 20})
    section = score_term_counts(
        terms, {"beta": 1, "alpha": 2, "remote": 1.6, "guide": 2}, 5, replace(stats, avg_doc_len=16)
    )
    chunks = [
        score_term_counts(terms, {"alpha": 2, "remote": 0.8, "guide": 2}, 4, stats),
        score_term_counts(terms, {"beta": 1, "remote": 0.8, "guide": 2}, 3, stats),
    ]
    expected = [0.65 * chunk + 0.35 * section for chunk in chunks]
    ranked = score_candidates_with_section_bm25(records, terms, stats, **kwargs)
    assert [(c.chunk_id.int, c.score, c.keyword_score) for c in ranked] == [
        (2, expected[1], expected[1]), (1, expected[0], expected[0])
    ]


def test_document_score_deduplicates_overlap_across_headings():
    text = "alpha err_619 beta"
    end = text.index(" beta")
    records = [
        _record(1, 1, "scope", text[:end]),
        _record(2, 1, "repair", text[6:], start=6),
        _record(3, 2, "scope", text[:end]),
        _record(4, 2, "repair", text[end:], start=end),
    ]
    stats = CorpusLexicalStats(100, 8, {"err_619": 2, "beta": 5})
    ranked = score_candidates_with_section_bm25(records, ["err_619", "beta"], stats, doc_weight=0.12)
    scores = {hit.chunk_id.int: hit.score for hit in ranked}
    # 首块内容相同，若第二块的重叠词频或长度重复计入，文档贡献会不同。
    assert scores[1] == scores[3]


def test_document_counts_filename_each_heading_and_shared_alias_once():
    records = [
        _record(1, 1, "scope", "text", filename="guide", aliases="dial"),
        _record(2, 1, "scope", "text", start=5, filename="guide", aliases="dial"),
        _record(3, 1, "repair", "text", start=10, filename="guide", aliases="dial reset"),
    ]
    terms = ["scope", "repair", "guide", "dial", "reset"]
    stats = CorpusLexicalStats(100, 4, dict.fromkeys(terms, 5))
    chunk = score_term_counts(terms, {"scope": 2, "guide": 2, "dial": 0.8}, 3, stats)
    document = score_term_counts(
        terms, {"scope": 2, "repair": 2, "guide": 2, "dial": 0.8, "reset": 0.8},
        6, replace(stats, avg_doc_len=12),
    )
    ranked = score_candidates_with_section_bm25(records, terms, stats, section_weight=0, doc_weight=0.3)
    first = next(hit for hit in ranked if hit.chunk_id.int == 1)
    assert first.score == 0.7 * chunk + 0.3 * document


def test_extreme_weights_keep_fifteen_percent_chunk_signal():
    records = [_record(1, 1, "scope", "alpha"), _record(2, 1, "scope", "beta", start=8)]
    stats = CorpusLexicalStats(100, 6, {"alpha": 10})
    ranked = score_candidates_with_section_bm25(
        records, ["alpha"], stats, section_weight=100, doc_weight=100,
    )
    chunk = score_term_counts(["alpha"], {"alpha": 1}, 2, stats)
    # 同章节、同文档的两个候选共享聚合分，分差只来自块权重。
    assert ranked[0].score - ranked[1].score == pytest.approx(0.15 * chunk)
