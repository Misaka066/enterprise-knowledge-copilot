"""metadata-aware 切片。

策略(对应 plan.md 5.1):
- 优先按**结构边界**切:heading_path 变化即开新切片,避免跨章节混杂。
- 同一标题下按 token 上限收敛(默认上限 500),相邻切片保留受控句级**重叠**(默认 ≤80 token)防句界割裂。
- 每个切片携带 heading_path / page_from..to / char_start..end / token_count,保证引用可溯源。

切片 content 直接取自规范化全文的 [char_start, char_end] 切片,保证与原文一致。
"""
import re
from dataclasses import dataclass

from app.ingestion.base import Block, ChunkDraft, ParsedDocument
from app.ingestion.tokenizer import estimate_tokens

_BLOCK_SEP = "\n\n"
# 句子边界:
# 1) CJK/通用句末标点(含后续引号/括号)或换行;
# 2) 英文句号后接空白或结尾(通过 _is_non_sentence_period 避开缩写与行首编号)。
_SENT_END = re.compile(
    r"""(?:[。！？!?；;]+[”’"')\]）】]*|\n+|\.+[”’"')\]）】]*(?=\s|$))"""
)
_LINE_LIST_PREFIX = re.compile(r"(?:^|\n)\s*(?:\d+(?:\.\d+)*|[A-Za-z])$")
_TRAILING_WORD = re.compile(r"([A-Za-z]+(?:\.[A-Za-z]+)*)$")
_NON_SENTENCE_ABBREVS = frozenset(
    {
        "e.g",
        "i.e",
        "etc",
        "vs",
        "dr",
        "mr",
        "mrs",
        "ms",
        "prof",
        "jr",
        "sr",
        "inc",
        "ltd",
        "corp",
        "co",
        "no",
        "fig",
        "ref",
        "sec",
        "art",
        "st",
        "u.s",
        "u.k",
    }
)


@dataclass
class _Unit:
    """打包的最小单位(句子),携带绝对字符偏移与结构信息。"""

    text: str
    heading_path: list[str]
    page: int
    char_start: int
    char_end: int
    block_type: str = "text"
    bbox: dict | list[float] | None = None
    asset_ref: str | None = None
    source_ref: str = ""
    parser_name: str = "native"
    confidence: float = 1.0
    metadata: dict | None = None


def _is_non_sentence_period(text: str, dot_index: int) -> bool:
    """判断位于 dot_index 的英文句号是否属于缩写或行首编号,避免误断句。"""
    before = text[:dot_index]
    if _LINE_LIST_PREFIX.search(before):
        return True
    word_match = _TRAILING_WORD.search(before)
    if word_match and word_match.group(1).lower() in _NON_SENTENCE_ABBREVS:
        return True
    return False


def _split_spans(text: str) -> list[tuple[int, int]]:
    """把一段文本切成句级 span(含结尾标点),返回 [(start, end), ...]。"""
    spans: list[tuple[int, int]] = []
    start = 0
    for m in _SENT_END.finditer(text):
        token = m.group(0)
        if token.startswith(".") and _is_non_sentence_period(text, m.start()):
            continue
        end = m.end()
        spans.append((start, end))
        start = end
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def is_placeholder_image(block: Block) -> bool:
    return block.block_type == "image" and bool((block.metadata or {}).get("placeholder"))


def placeholder_fold_targets(blocks: list[Block]) -> dict[int, tuple[int, str] | None]:
    """Where each not-yet-described image goes: ``(block index, "after"|"before")``.

    An inline screenshot joins the nearest text block under the same heading,
    preferring the one before it, so it neither becomes a chunk of its own nor
    splits the surrounding steps (Q-04). ``None`` means no such neighbour.
    """

    targets: dict[int, tuple[int, str] | None] = {}
    for index, block in enumerate(blocks):
        if not is_placeholder_image(block):
            continue
        target: tuple[int, str] | None = None
        for step, side in ((-1, "after"), (1, "before")):
            cursor = index + step
            while 0 <= cursor < len(blocks) and is_placeholder_image(blocks[cursor]):
                cursor += step
            if 0 <= cursor < len(blocks):
                neighbour = blocks[cursor]
                if neighbour.block_type == "text" and neighbour.heading_path == block.heading_path:
                    target = (cursor, side)
                    break
        targets[index] = target
    return targets


def _inline_image(block: Block) -> dict:
    metadata = block.metadata or {}
    return {
        "relationship_id": metadata.get("relationship_id"),
        "content_hash": metadata.get("content_hash"),
        "source_ref": block.source_ref,
        "source_position": metadata.get("source_position"),
    }


def _build_units(parsed: ParsedDocument) -> tuple[list[_Unit], str]:
    """把 Block 序列拼成规范化全文,并切成带绝对偏移的句级 Unit。"""
    units: list[_Unit] = []
    parts: list[str] = []
    offset = 0
    folded: dict[tuple[int, str], list[dict]] = {}
    for image_index, target in placeholder_fold_targets(parsed.blocks).items():
        if target is not None:
            folded.setdefault(target, []).append(_inline_image(parsed.blocks[image_index]))
    blocks = [block for block in parsed.blocks if not is_placeholder_image(block)]
    kept_index = [index for index, block in enumerate(parsed.blocks) if not is_placeholder_image(block)]
    last = len(blocks) - 1

    for i, block in enumerate(blocks):
        block_start = offset
        parts.append(block.text)
        spans = [(0, len(block.text))] if block.block_type != "text" else _split_spans(block.text)
        spans = [(ls, le) for ls, le in spans if block.text[ls:le].strip()]
        before = folded.get((kept_index[i], "before"), [])
        after = folded.get((kept_index[i], "after"), [])
        for position, (ls, le) in enumerate(spans):
            text = block.text[ls:le].strip()
            metadata = block.metadata
            images = (before if position == 0 else []) + (after if position == len(spans) - 1 else [])
            if images:
                metadata = {**(block.metadata or {}), "inline_images": images}
            if text:
                units.append(
                    _Unit(
                        text=text,
                        heading_path=block.heading_path,
                        page=block.page,
                        char_start=block_start + ls,
                        char_end=block_start + le,
                        block_type=block.block_type,
                        bbox=block.bbox,
                        asset_ref=block.asset_ref,
                        source_ref=block.source_ref,
                        parser_name=block.parser_name,
                        confidence=block.confidence,
                        metadata=metadata,
                    )
                )
        offset += len(block.text)
        if i != last:
            parts.append(_BLOCK_SEP)
            offset += len(_BLOCK_SEP)

    return units, "".join(parts)


def _group_metadata(group: list[_Unit]) -> dict:
    metadata = dict(group[0].metadata or {})
    metadata.pop("inline_images", None)
    images: list[dict] = []
    for unit in group:
        for image in (unit.metadata or {}).get("inline_images", []):
            if image not in images:
                images.append(image)
    if images:
        metadata["inline_images"] = images
    return metadata


def chunk_document(
    parsed: ParsedDocument,
    *,
    max_tokens: int = 500,
    overlap_tokens: int = 80,
) -> list[ChunkDraft]:
    units, full_text = _build_units(parsed)
    if not units:
        return []

    drafts: list[ChunkDraft] = []
    seq = 0

    def heading_of(group: list[_Unit]) -> str:
        for u in group:
            if u.heading_path:
                return " > ".join(u.heading_path)
        return ""

    def block_type_of(group: list[_Unit]) -> str:
        for u in group:
            if u.block_type != "text":
                return u.block_type
        return "text"

    def emit(group: list[_Unit]) -> None:
        nonlocal seq
        if not group:
            return
        cs = group[0].char_start
        ce = group[-1].char_end
        content = full_text[cs:ce].strip()
        if not content:
            return
        pages = [u.page for u in group if u.page]
        drafts.append(
            ChunkDraft(
                seq=seq,
                content=content,
                heading_path=heading_of(group),
                page_from=min(pages) if pages else 0,
                page_to=max(pages) if pages else 0,
                char_start=cs,
                char_end=ce,
                token_count=estimate_tokens(content),
                block_type=block_type_of(group),
                bbox=group[0].bbox,
                asset_ref=group[0].asset_ref,
                source_ref=group[0].source_ref,
                parser_name=group[0].parser_name,
                parse_confidence=min(u.confidence for u in group),
                metadata=_group_metadata(group),
            )
        )
        seq += 1

    effective_overlap = min(max(0, overlap_tokens), max(0, max_tokens // 2))
    overlap_ceiling = min(
        max(0, max_tokens // 2),
        effective_overlap + max(24, effective_overlap // 2),
    )

    def make_overlap(prev: list[_Unit]) -> list[_Unit]:
        """从上一切片尾部取受控重叠 unit 作为下一切片开头。

        不变量:
        - 永不复制 prev[0],确保相邻切片 char_start 严格前进,避免滚雪球重复;
        - 重叠总长度受 overlap_ceiling(<= max_tokens // 2)硬上限约束,超长单句不整段滚入重叠。
        """
        tail: list[_Unit] = []
        total = 0
        if effective_overlap <= 0 or len(prev) <= 1:
            return tail
        for u in reversed(prev[1:]):
            unit_tokens = estimate_tokens(u.text)
            if total + unit_tokens > overlap_ceiling:
                break
            tail.insert(0, u)
            total += unit_tokens
            if total >= effective_overlap:
                break
        return tail

    def flush_section(groups: list[tuple[list[_Unit], int]]) -> None:
        if effective_overlap > 0 and len(groups) >= 2:
            last_group, overlap_count = groups[-1]
            new_units = last_group[overlap_count:]
            if not new_units:
                groups.pop()
            elif overlap_count > 0:
                prev_group, _ = groups[-2]
                overlap_tok = sum(estimate_tokens(u.text) for u in last_group[:overlap_count])
                new_tok = sum(estimate_tokens(u.text) for u in new_units)
                prev_tok = sum(estimate_tokens(u.text) for u in prev_group)
                stub_limit = min(48, max(16, max_tokens // 10))
                merge_ceiling = max_tokens + min(64, max(24, max_tokens // 8))
                if (
                    new_tok <= stub_limit
                    and new_tok <= overlap_tok
                    and prev_tok + new_tok <= merge_ceiling
                ):
                    prev_group.extend(new_units)
                    groups.pop()
        for group, _ in groups:
            emit(group)
        groups.clear()

    section_groups: list[tuple[list[_Unit], int]] = []
    cur: list[_Unit] = []
    cur_tokens = 0
    cur_overlap_count = 0
    for unit in units:
        ut = estimate_tokens(unit.text)
        # 结构边界:heading 变化 -> 不带重叠地开新切片
        if cur and (
            unit.heading_path != cur[-1].heading_path
            or unit.block_type != cur[-1].block_type
            or unit.asset_ref != cur[-1].asset_ref
            or (
                unit.block_type == "table"
                and (unit.metadata or {}).get("table_segment")
                != (cur[-1].metadata or {}).get("table_segment")
            )
        ):
            section_groups.append((cur, cur_overlap_count))
            flush_section(section_groups)
            cur, cur_tokens, cur_overlap_count = [], 0, 0
        # 容量边界:超过 token 上限 -> 带受控重叠地开新切片
        if cur and cur_tokens + ut > max_tokens:
            prev = cur
            section_groups.append((prev, cur_overlap_count))
            cur = make_overlap(prev)
            cur_overlap_count = len(cur)
            cur_tokens = sum(estimate_tokens(u.text) for u in cur)
        cur.append(unit)
        cur_tokens += ut

    if cur:
        section_groups.append((cur, cur_overlap_count))
    flush_section(section_groups)
    return drafts
