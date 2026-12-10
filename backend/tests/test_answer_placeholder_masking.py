"""Answers never show internal redaction placeholders such as "[PHONE_1]"."""
import unittest

from app.ingestion.redaction import (
    REDACTED_LABEL,
    PlaceholderStreamMasker,
    mask_redaction_placeholders,
)
from app.providers.base import LLMResult
from app.rag.execution import RagExecutionEngine


def _stream(pieces):
    masker = PlaceholderStreamMasker()
    out = [masker.feed(piece) for piece in pieces]
    return "".join(out) + masker.flush()


class MaskingTest(unittest.TestCase):
    def test_masks_every_placeholder_kind_and_keeps_citations(self):
        self.assertEqual(
            f"号码{REDACTED_LABEL}与{REDACTED_LABEL}不对外公开 [1][2]。",
            mask_redaction_placeholders("号码[PHONE_1]与[ID_CARD_12]不对外公开 [1][2]。"),
        )
        self.assertEqual("[NOTE_1] [phone_1]", mask_redaction_placeholders("[NOTE_1] [phone_1]"))

    def test_a_placeholder_split_across_deltas_is_still_masked(self):
        for pieces in (["仅以 [PH", "ONE_1] 表示 [1]。"], ["a [", "PHONE", "_1", "]b"],
                       ["见 [1", "] 与 [2]"], ["结尾 ["]):
            with self.subTest(pieces=pieces):
                self.assertEqual(mask_redaction_placeholders("".join(pieces)), _stream(pieces))


class _StreamingLLM:
    def __init__(self, pieces):
        self.pieces = pieces

    async def stream(self, messages, **kwargs):
        for piece in self.pieces:
            yield piece


class _GeneratingLLM:
    async def generate(self, messages, **kwargs):
        return LLMResult(content="号码 [PHONE_1] 不公开 [1]。")


class EngineStreamTest(unittest.IsolatedAsyncioTestCase):
    async def test_streamed_and_generated_answers_are_masked(self):
        for provider in (_StreamingLLM(["号码 [PHO", "NE_1] 不公开 [1]。"]), _GeneratingLLM()):
            with self.subTest(provider=type(provider).__name__):
                pieces = [piece async for piece in
                          RagExecutionEngine._stream_provider_answer(provider, [])]
                self.assertEqual(f"号码 {REDACTED_LABEL} 不公开 [1]。", "".join(pieces))


if __name__ == "__main__":
    unittest.main()
