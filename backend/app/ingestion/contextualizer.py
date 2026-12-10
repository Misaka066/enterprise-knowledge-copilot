"""Deterministic and bounded-batch contextual retrieval text generation."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from app.ingestion.base import ChunkDraft, ParsedDocument
from app.ingestion.tokenizer import estimate_tokens
from app.providers.base import LLMProvider
from app.providers.gateway import get_llm

_SPACE_RE = re.compile(r"\s+")
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)
EMBEDDING_CONTEXT_MODES = ("legacy_excerpt", "clean_heading")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ContextualizationBatchResult:
    texts: list[str]
    warnings: list[str]
    aliases: list[list[str]] = field(default_factory=list)


def _compact(value: str) -> str:
    return _SPACE_RE.sub(" ", value).strip()


def document_excerpt(parsed: ParsedDocument, *, max_chars: int = 320) -> str:
    parts: list[str] = []
    total = 0
    for block in parsed.blocks:
        if block.block_type == "image" and (block.metadata or {}).get("placeholder"):
            continue
        text = _compact(block.text)
        if not text:
            continue
        remaining = max_chars - total
        if remaining <= 0:
            break
        parts.append(text[:remaining])
        total += len(parts[-1])
    return _compact(" ".join(parts))


def _insert_llm_context(baseline: str, generated: str) -> str:
    compact = _compact(generated)[:500]
    if not compact:
        return baseline
    marker = "\n片段: "
    if marker not in baseline:
        return f"{baseline}\nLLM上下文: {compact}"
    head, tail = baseline.split(marker, 1)
    return f"{head}\nLLM上下文: {compact}{marker}{tail}"


def build_contextualized_content(
    *,
    filename: str,
    parsed: ParsedDocument,
    draft: ChunkDraft,
    include_excerpt: bool = True,
) -> str:
    """Add deterministic document context while retaining the original chunk last."""

    context: list[str] = [f"文档: {filename}"]
    if draft.heading_path:
        context.append(f"标题路径: {draft.heading_path}")
    if draft.page_from or draft.page_to:
        page_to = draft.page_to or draft.page_from
        context.append(f"页码: {draft.page_from}-{page_to}")
    if include_excerpt:
        excerpt = document_excerpt(parsed)
        if excerpt:
            context.append(f"文档摘要: {excerpt}")
    context.append(f"片段: {draft.content}")
    return "\n".join(context)


def _batch_messages(
    *, filename: str, parsed: ParsedDocument, drafts: list[ChunkDraft]
) -> list[dict]:
    items = [
        {
            "seq": draft.seq,
            "heading_path": draft.heading_path or "-",
            "content": draft.content,
        }
        for draft in drafts
    ]
    return [
        {
            "role": "system",
            "content": (
                "你是企业知识库批量上下文生成器。为每个片段生成一句有助于检索的中文背景，"
                "并可选补充 3-5 个员工常用的口语检索词、系统简称或缩写放入 aliases。"
                "不得改写或遗漏 seq。只输出 JSON："
                "{\"items\":[{\"seq\":0,\"context\":\"一句背景\",\"aliases\":[\"别名1\",\"缩写2\"]}]}。"
            ),
        },
        {
            "role": "user",
            "content": (
                f"文件名: {filename}\n文档摘要: {document_excerpt(parsed, max_chars=800) or '-'}\n"
                f"待处理片段:\n{json.dumps(items, ensure_ascii=False)}"
            ),
        },
    ]


def _partition_drafts(
    *,
    filename: str,
    parsed: ParsedDocument,
    drafts: list[ChunkDraft],
    max_prompt_tokens: int,
    max_batch_items: int,
) -> list[list[ChunkDraft]]:
    batches: list[list[ChunkDraft]] = []
    current: list[ChunkDraft] = []
    for draft in drafts:
        proposed = current + [draft]
        messages = _batch_messages(filename=filename, parsed=parsed, drafts=proposed)
        tokens = sum(estimate_tokens(str(message.get("content", ""))) for message in messages)
        if current and (len(proposed) > max_batch_items or tokens > max_prompt_tokens):
            batches.append(current)
            current = [draft]
        else:
            current = proposed
    if current:
        batches.append(current)
    return batches


def _parse_aliases(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    aliases: list[str] = []
    seen: set[str] = set()
    for item in raw:
        compact = _compact(str(item or ""))[:64]
        key = compact.casefold()
        if compact and key not in seen:
            seen.add(key)
            aliases.append(compact)
        if len(aliases) >= 6:
            break
    return aliases


def _parse_items(content: str, expected: set[int]) -> tuple[dict[int, str], dict[int, list[str]]]:
    match = _JSON_OBJECT_RE.search((content or "").strip())
    if match is None:
        compact = _compact(content or "")[:500]
        if len(expected) == 1 and compact:
            return {next(iter(expected)): compact}, {}
        return {}, {}
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return {}, {}
    rows = data.get("items")
    if not isinstance(rows, list):
        return {}, {}
    parsed: dict[int, str] = {}
    aliases_by_seq: dict[int, list[str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            seq = int(row.get("seq"))
        except (TypeError, ValueError):
            continue
        context = _compact(str(row.get("context") or ""))[:500]
        if seq in expected and seq not in parsed and context:
            parsed[seq] = context
            parsed_aliases = _parse_aliases(row.get("aliases"))
            if parsed_aliases:
                aliases_by_seq[seq] = parsed_aliases
    return parsed, aliases_by_seq


async def build_contextualized_contents_with_llm(
    *,
    filename: str,
    parsed: ParsedDocument,
    drafts: list[ChunkDraft],
    llm: LLMProvider | None = None,
    runtime_settings: dict[str, Any] | None = None,
    max_prompt_tokens: int = 6000,
    max_batch_items: int = 8,
    include_excerpt: bool = True,
) -> ContextualizationBatchResult:
    baselines = {
        draft.seq: build_contextualized_content(
            filename=filename,
            parsed=parsed,
            draft=draft,
            include_excerpt=include_excerpt,
        )
        for draft in drafts
    }
    if not drafts:
        return ContextualizationBatchResult(texts=[], warnings=[], aliases=[])

    generated_by_seq: dict[int, str] = {}
    aliases_by_seq: dict[int, list[str]] = {}
    warnings: list[str] = []
    prompt_limit = max(256, int(max_prompt_tokens))
    batches = _partition_drafts(
        filename=filename,
        parsed=parsed,
        drafts=drafts,
        max_prompt_tokens=prompt_limit,
        max_batch_items=max(1, min(8, int(max_batch_items))),
    )
    for batch in batches:
        messages = _batch_messages(filename=filename, parsed=parsed, drafts=batch)
        prompt_tokens = sum(
            estimate_tokens(str(message.get("content", ""))) for message in messages
        )
        expected = {draft.seq for draft in batch}
        if prompt_tokens > prompt_limit:
            warnings.append(
                "llm_contextualizer_fallback:"
                + ",".join(str(seq) for seq in sorted(expected))
            )
            continue
        provider = llm or get_llm(
            runtime_settings,
            purpose="contextualizer",
            max_output_tokens=min(1024, max(256, len(batch) * 96)),
        )
        try:
            result = await provider.generate(messages)
            parsed_items, parsed_aliases = _parse_items(result.content, expected)
        except Exception as exc:  # Optional enrichment always degrades to deterministic text.
            logger.warning("LLM contextualizer batch failed: %s", type(exc).__name__)
            parsed_items, parsed_aliases = {}, {}
        missing = expected - set(parsed_items)
        if missing:
            warnings.append(
                "llm_contextualizer_fallback:" + ",".join(str(seq) for seq in sorted(missing))
            )
        generated_by_seq.update(parsed_items)
        aliases_by_seq.update(parsed_aliases)

    return ContextualizationBatchResult(
        texts=[
            _insert_llm_context(baselines[draft.seq], generated_by_seq.get(draft.seq, ""))
            for draft in drafts
        ],
        warnings=warnings,
        aliases=[aliases_by_seq.get(draft.seq, []) for draft in drafts],
    )


async def build_contextualized_content_with_llm(
    *,
    filename: str,
    parsed: ParsedDocument,
    draft: ChunkDraft,
    llm: LLMProvider | None = None,
    runtime_settings: dict[str, Any] | None = None,
) -> str:
    """Backward-compatible one-chunk adapter over the bounded batch interface."""

    result = await build_contextualized_contents_with_llm(
        filename=filename,
        parsed=parsed,
        drafts=[draft],
        llm=llm,
        runtime_settings=runtime_settings,
    )
    return result.texts[0]
