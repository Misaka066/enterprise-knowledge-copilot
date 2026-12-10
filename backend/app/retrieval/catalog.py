"""权限与适用期受控的 KB 紧凑词法目录（R-104）。

为在线规划器/纠错规划器提供当前可访问知识库的真实文档名与顶级章节标题，
避免私有知识库场景下 LLM 凭空臆造不存在的系统代号或制度名（防幻觉锚点）。
只返回脱敏后的文件名与标题路径，绝不包含文档正文。
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.redaction import redact_text_value
from app.models.chunk import Chunk
from app.models.document import Document
from app.retrieval.segmentation import lexical_query_tokens
from app.retrieval.vector_search import served_version_condition


def _top_heading(heading_path: str) -> str:
    parts = [part.strip() for part in (heading_path or "").split(">") if part.strip()]
    if not parts:
        return ""
    return " > ".join(parts[:2])[:64]


async def load_kb_lexical_catalog(
    db: Any,
    kb_ids: list[uuid.UUID] | None,
    *,
    preview_version_ids: list[uuid.UUID] | None = None,
    query: str | None = None,
    max_docs: int = 40,
    max_headings_per_doc: int = 3,
    max_chars: int = 3200,
) -> list[dict[str, Any]]:
    """加载权限与适用期内的紧凑目录。提供查询时优先保留名称或标题匹配的文档。"""
    if not isinstance(db, AsyncSession) or kb_ids == []:
        return []
    query = (query or "").strip()
    max_scan_docs = max(max_docs * 10, 400) if query else max_docs
    row_limit = max(2000, max_docs * 50) if query else max(600, max_docs * 20)
    stmt = (
        select(Document.id, Document.filename, Chunk.heading_path)
        .join(Chunk, Chunk.document_id == Document.id)
        .where(served_version_condition(preview_version_ids))
        .distinct()
        .order_by(Document.filename, Chunk.heading_path)
        .limit(row_limit)
    )
    if kb_ids is not None:
        stmt = stmt.where(Chunk.knowledge_base_id.in_(kb_ids))

    rows = (await db.execute(stmt)).all()
    grouped: dict[uuid.UUID, dict[str, Any]] = {}
    for doc_id, filename, heading_path in rows:
        entry = grouped.get(doc_id)
        if entry is None:
            if len(grouped) >= max_scan_docs:
                continue
            safe_name = redact_text_value(str(filename or ""))[0].strip()
            if not safe_name:
                continue
            entry = {"document": safe_name, "headings": []}
            grouped[doc_id] = entry
        heading = _top_heading(redact_text_value(str(heading_path or ""))[0])
        if (
            heading
            and heading not in entry["headings"]
            and len(entry["headings"]) < max_headings_per_doc
        ):
            entry["headings"].append(heading)

    entries = list(grouped.values())
    if query and len(entries) > max_docs:
        query_tokens = set(lexical_query_tokens(query))

        def rank_key(entry: dict[str, Any]) -> tuple[int, str]:
            text = f"{entry['document']} {' '.join(entry['headings'])}"
            match_score = len(query_tokens.intersection(lexical_query_tokens(text)))
            lower_text = text.lower()
            match_score += sum(token in lower_text for token in query_tokens)
            return -match_score, entry["document"]

        entries = sorted(entries, key=rank_key)[:max_docs]

    catalog: list[dict[str, Any]] = []
    used_chars = 0
    for entry in entries:
        cost = len(entry["document"]) + sum(len(h) + 2 for h in entry["headings"]) + 16
        if catalog and used_chars + cost > max_chars:
            break
        catalog.append(entry)
        used_chars += cost
    return catalog
