import unittest
from unittest.mock import AsyncMock

from app.ingestion.base import Block, ChunkDraft, ParsedDocument
from app.ingestion.contextualizer import (
    build_contextualized_content,
    build_contextualized_content_with_llm,
    build_contextualized_contents_with_llm,
)
from app.providers.base import LLMResult


def _parsed() -> ParsedDocument:
    return ParsedDocument(
        blocks=[
            Block(text="差旅制度说明", heading_path=["制度"], page=1),
            Block(text="员工应在行程结束后7天内提交报销申请。", heading_path=["制度", "差旅"], page=1),
        ],
    )


def _draft() -> ChunkDraft:
    return ChunkDraft(
        seq=0,
        content="员工应在行程结束后7天内提交报销申请。",
        heading_path="制度 > 差旅",
        page_from=1,
        page_to=1,
        char_start=0,
        char_end=18,
        token_count=18,
    )


class FakeContextLLM:
    def __init__(self, content: str):
        self.content = content
        self.messages: list[dict] = []

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        self.messages = messages
        return LLMResult(content=self.content)


class FailingContextLLM:
    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        raise RuntimeError("context model unavailable")


class SequencedContextLLM:
    def __init__(self, contents: list[str]):
        self.contents = contents
        self.calls = 0

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        content = self.contents[self.calls]
        self.calls += 1
        return LLMResult(content=content)


class ContextualizerTest(unittest.IsolatedAsyncioTestCase):
    async def test_oversized_single_chunk_uses_deterministic_fallback_without_llm(self) -> None:
        oversized = ChunkDraft(
            seq=7,
            content="超长片段" * 1000,
            heading_path="制度",
            page_from=1,
            page_to=1,
            char_start=0,
            char_end=4000,
            token_count=4000,
        )
        llm = AsyncMock()

        result = await build_contextualized_contents_with_llm(
            filename="policy.md",
            parsed=_parsed(),
            drafts=[oversized],
            llm=llm,
            max_prompt_tokens=256,
        )

        llm.generate.assert_not_awaited()
        self.assertNotIn("LLM上下文:", result.texts[0])
        self.assertEqual(["llm_contextualizer_fallback:7"], result.warnings)

    async def test_missing_batch_item_falls_back_only_that_chunk_without_retry(self) -> None:
        drafts = [
            ChunkDraft(
                seq=index,
                content=f"片段 {index}",
                heading_path="制度",
                page_from=1,
                page_to=1,
                char_start=index * 10,
                char_end=index * 10 + 5,
                token_count=5,
            )
            for index in range(2)
        ]
        llm = SequencedContextLLM(
            ['{"items":[{"seq":0,"context":"有效上下文"}]}']
        )

        result = await build_contextualized_contents_with_llm(
            filename="policy.md",
            parsed=_parsed(),
            drafts=drafts,
            llm=llm,
        )

        self.assertEqual(1, llm.calls)
        self.assertIn("LLM上下文: 有效上下文", result.texts[0])
        self.assertNotIn("LLM上下文:", result.texts[1])
        self.assertEqual(["llm_contextualizer_fallback:1"], result.warnings)

    async def test_batches_twelve_chunks_into_at_most_two_model_requests(self) -> None:
        drafts = [
            ChunkDraft(
                seq=index,
                content=f"片段 {index}",
                heading_path="制度",
                page_from=1,
                page_to=1,
                char_start=index * 10,
                char_end=index * 10 + 5,
                token_count=5,
            )
            for index in range(12)
        ]
        llm = SequencedContextLLM(
            [
                '{"items":['
                + ",".join(
                    f'{{"seq":{index},"context":"上下文 {index}"}}'
                    for index in range(8)
                )
                + "]}",
                '{"items":['
                + ",".join(
                    f'{{"seq":{index},"context":"上下文 {index}"}}'
                    for index in range(8, 12)
                )
                + "]}",
            ]
        )

        result = await build_contextualized_contents_with_llm(
            filename="policy.md",
            parsed=_parsed(),
            drafts=drafts,
            llm=llm,
            max_prompt_tokens=6000,
        )

        self.assertEqual(2, llm.calls)
        self.assertEqual(12, len(result.texts))
        self.assertEqual([], result.warnings)
        self.assertIn("LLM上下文: 上下文 11", result.texts[11])

    async def test_llm_contextualizer_keeps_original_chunk_after_generated_context(self) -> None:
        llm = FakeContextLLM("该片段说明差旅报销申请的提交时限。")

        result = await build_contextualized_content_with_llm(
            filename="policy.md",
            parsed=_parsed(),
            draft=_draft(),
            llm=llm,
        )

        self.assertIn("LLM上下文: 该片段说明差旅报销申请的提交时限。", result)
        self.assertIn("片段: 员工应在行程结束后7天内提交报销申请。", result)
        self.assertIn("policy.md", llm.messages[-1]["content"])

    async def test_llm_contextualizer_falls_back_to_baseline_on_failure(self) -> None:
        parsed = _parsed()
        draft = _draft()

        result = await build_contextualized_content_with_llm(
            filename="policy.md",
            parsed=parsed,
            draft=draft,
            llm=FailingContextLLM(),
        )

        self.assertEqual(
            build_contextualized_content(filename="policy.md", parsed=parsed, draft=draft),
            result,
        )

    def test_clean_heading_mode_omits_shared_document_excerpt(self) -> None:
        parsed = _parsed()
        draft = _draft()

        legacy = build_contextualized_content(filename="policy.md", parsed=parsed, draft=draft)
        clean = build_contextualized_content(
            filename="policy.md", parsed=parsed, draft=draft, include_excerpt=False
        )
        self.assertIn("文档摘要: 差旅制度说明", legacy)
        self.assertNotIn("文档摘要:", clean)
        self.assertIn("文档: policy.md", clean)
        self.assertIn("标题路径: 制度 > 差旅", clean)
        self.assertIn("片段: 员工应在行程结束后7天内提交报销申请。", clean)


if __name__ == "__main__":
    unittest.main()
