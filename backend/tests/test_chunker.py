"""结构化分块器的断句边界、受控重叠上限与尾残片吸收回归测试。"""
from __future__ import annotations

import unittest

from app.ingestion.base import Block, ParsedDocument
from app.ingestion.chunker import _split_spans, chunk_document
from app.ingestion.tokenizer import estimate_tokens


class ChunkerBoundaryAndOverlapTest(unittest.TestCase):
    def test_english_sentence_periods_split_without_breaking_numbers_urls_or_abbreviations(self) -> None:
        text = (
            "1. Review section 2.1 (e.g. policy v1.2 at docs.gitlab.com) carefully. "
            "Dr. Smith approved the Inc. exemption. "
            "Next step starts immediately."
        )
        spans = [text[s:e].strip() for s, e in _split_spans(text) if text[s:e].strip()]
        self.assertEqual(
            [
                "1. Review section 2.1 (e.g. policy v1.2 at docs.gitlab.com) carefully.",
                "Dr. Smith approved the Inc. exemption.",
                "Next step starts immediately.",
            ],
            spans,
        )

    def test_oversized_single_unit_never_snowballs_into_subsequent_chunks(self) -> None:
        # 模拟一个无法按句切分且接近/超过上限的超长单句，后接若干短句（复现 ENT-FIN-DEV-08 场景）
        giant_clause = "Clause 2.1 " + ("confidentiality obligation " * 72)
        parsed = ParsedDocument(
            blocks=[
                Block(text=giant_clause, heading_path=["Agreement", "2. Obligations"], page=1),
                Block(text="Short addendum one with extra operational obligations for review.", heading_path=["Agreement", "2. Obligations"], page=1),
                Block(text="Short addendum two with further compliance requirements to note.", heading_path=["Agreement", "2. Obligations"], page=1),
                Block(text="Short addendum three concluding the obligation terms cleanly.", heading_path=["Agreement", "2. Obligations"], page=1),
            ]
        )
        drafts = chunk_document(parsed, max_tokens=500, overlap_tokens=80)
        self.assertEqual(2, len(drafts))
        for prev, nxt in zip(drafts, drafts[1:]):
            self.assertGreater(nxt.char_start, prev.char_start)
            overlap_chars = max(0, prev.char_end - nxt.char_start)
            self.assertEqual(0, overlap_chars)

    def test_overlap_respects_ceiling_and_absorbs_tiny_trailing_stub(self) -> None:
        sentences = [f"Sentence {i}: standard operating procedure detail for step {i}." for i in range(1, 36)]
        # 让最后一句非常短，单独切开会产生高占比重叠幽灵块
        tail_stub = "Done."
        blocks = [Block(text=" ".join(sentences) + " " + tail_stub, heading_path=["SOP", "Steps"], page=1)]
        parsed = ParsedDocument(blocks=blocks)

        drafts = chunk_document(parsed, max_tokens=200, overlap_tokens=60)
        self.assertGreaterEqual(len(drafts), 2)
        # 所有相邻块严格前进，且重叠部分不超过 max_tokens // 2
        for prev, nxt in zip(drafts, drafts[1:]):
            self.assertGreater(nxt.char_start, prev.char_start)
            if nxt.char_start < prev.char_end:
                overlap_text = prev.content[-(prev.char_end - nxt.char_start):]
                self.assertLessEqual(estimate_tokens(overlap_text), 100)
                overlap_ratio = (prev.char_end - nxt.char_start) / max(1, len(nxt.content))
                self.assertLess(overlap_ratio, 0.7)
        self.assertTrue(drafts[-1].content.endswith("Done."))

    def test_heading_boundary_still_resets_without_overlap(self) -> None:
        parsed = ParsedDocument(
            blocks=[
                Block(text="第一小节说明前提条件。需要提前申请权限。", heading_path=["指南", "前提条件"], page=1),
                Block(text="第二小节说明操作步骤。打开客户端登录。", heading_path=["指南", "操作步骤"], page=1),
            ]
        )
        drafts = chunk_document(parsed, max_tokens=500, overlap_tokens=80)
        self.assertEqual(2, len(drafts))
        self.assertGreaterEqual(drafts[1].char_start, drafts[0].char_end)
