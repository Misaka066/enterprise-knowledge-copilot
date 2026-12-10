"""按知识库构建知识图谱:遍历当前版本 chunk,LLM 抽实体/关系并 upsert。

幂等:重建前先清空该 KB 既有 entities/relations/mentions。实体按"名字(KB 内)"去重,
relation 的端点实体若未在 entities 列表出现也会按名补建,确保关系总能落地;每条关系记录
``evidence_chunk_id`` 以便检索时回溯证据。由 worker 任务 ``extract_graph`` 调用。
"""
import asyncio
import logging
import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import defer
from sqlalchemy.ext.asyncio import AsyncSession

from app.graph.extraction import ExtractionResult, _parse_extraction, extract_from_chunk
from app.models.chunk import Chunk
from app.models.document import Document
from app.models.graph import Entity, EntityMention, Relation

logger = logging.getLogger(__name__)
_GRAPH_PIPELINE_VERSION = "graph-extraction-v2-cache"


class GraphExtractionError(RuntimeError):
    """One or more chunk extractions failed during graph build."""


def _graph_fingerprint(runtime_settings: dict[str, Any] | None) -> str:
    runtime = runtime_settings or {}
    payload = json.dumps(
        {
            "version": _GRAPH_PIPELINE_VERSION,
            "provider_connection_id": runtime.get("llm_connection_id"),
            "provider": runtime.get("llm_provider"),
            "model": runtime.get("llm_model"),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _serialized_extraction(extraction: ExtractionResult) -> dict:
    return {
        "entities": [
            {
                "name": entity.name,
                "type": entity.type,
                "description": entity.description,
            }
            for entity in extraction.entities
        ],
        "relations": [
            {
                "source": relation.source,
                "target": relation.target,
                "type": relation.type,
            }
            for relation in extraction.relations
        ],
    }


def _cached_extraction(chunk: Chunk, fingerprint: str) -> ExtractionResult | None:
    raw_metadata = getattr(chunk, "block_metadata", None)
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    pipeline = metadata.get("_pipeline")
    if not isinstance(pipeline, dict) or pipeline.get("graph_fingerprint") != fingerprint:
        return None
    cached = pipeline.get("graph_extraction")
    if not isinstance(cached, dict):
        return None
    return _parse_extraction(json.dumps(cached, ensure_ascii=False))


def _store_extraction(chunk: Chunk, fingerprint: str, extraction: ExtractionResult) -> None:
    metadata = dict(getattr(chunk, "block_metadata", None) or {})
    pipeline = dict(metadata.get("_pipeline") or {})
    pipeline["graph_fingerprint"] = fingerprint
    pipeline["graph_extraction"] = _serialized_extraction(extraction)
    metadata["_pipeline"] = pipeline
    chunk.block_metadata = metadata


async def _current_chunks(db: AsyncSession, kb_id: uuid.UUID) -> list[Chunk]:
    # finding-09: defer the embedding vector column. Each row's vector is
    # O(embedding_dim) floats; loading it for thousands of chunks when we
    # only need id/content/metadata triples dominates both network and
    # memory. The graph build path never reads chunk.embedding.
    stmt = (
        select(Chunk)
        .options(defer(Chunk.embedding))
        .join(Document, Document.id == Chunk.document_id)
        .where(
            Chunk.knowledge_base_id == kb_id,
            Chunk.document_version_id == Document.current_version_id,
        )
        .order_by(Chunk.document_id, Chunk.seq)
    )
    return list(await db.scalars(stmt))


async def current_graph_source_fingerprint(
    db: AsyncSession, kb_id: uuid.UUID
) -> str:
    """Hash the current chunk identity/content set, excluding graph cache metadata."""

    chunks = await _current_chunks(db, kb_id)
    payload = "\n".join(
        f"{chunk.id}:{chunk.document_version_id}:{chunk.content_hash or hashlib.sha256(chunk.content.encode('utf-8')).hexdigest()}"
        for chunk in chunks
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _clear_graph(db: AsyncSession, kb_id: uuid.UUID) -> None:
    entity_ids = select(Entity.id).where(Entity.knowledge_base_id == kb_id)
    await db.execute(delete(EntityMention).where(EntityMention.entity_id.in_(entity_ids)))
    await db.execute(delete(Relation).where(Relation.knowledge_base_id == kb_id))
    await db.execute(delete(Entity).where(Entity.knowledge_base_id == kb_id))
    await db.flush()


async def build_graph(
    db: AsyncSession,
    kb_id: uuid.UUID,
    *,
    runtime_settings: dict[str, Any] | None = None,
    progress_cb: Callable[[int], Awaitable[None]] | None = None,
) -> dict[str, int]:
    """重建 KB 的知识图谱,返回 {chunks, entities, relations} 计数。

    ``progress_cb`` 若提供,按已处理 chunk 比例上报 10→95 的进度(供 IngestJob 落库)。
    """
    chunks = await _current_chunks(db, kb_id)
    await _clear_graph(db, kb_id)
    total = len(chunks) or 1
    if progress_cb is not None:
        await progress_cb(10)

    entity_by_name: dict[str, Entity] = {}
    relation_count = 0
    fingerprint = _graph_fingerprint(runtime_settings)

    def get_or_create_entity(name: str, type_: str = "", description: str = "") -> Entity:
        existing = entity_by_name.get(name)
        if existing is not None:
            if type_ and not existing.type:
                existing.type = type_
            if description and not existing.description:
                existing.description = description
            return existing
        entity = Entity(
            id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            name=name,
            type=type_,
            description=description,
        )
        entity_by_name[name] = entity
        db.add(entity)
        return entity

    # finding-03: split extraction (network-bound, parallelisable) from
    # persistence (shared state, must be serial). We gather extractions
    # under a concurrency cap, then walk the results in order to update
    # entity_by_name / persist EntityMention / Relation rows.
    runtime = runtime_settings or {}
    concurrency = max(1, int(runtime.get("graph_extraction_concurrency", 8)))
    semaphore = asyncio.Semaphore(concurrency)

    async def extract_one(
        index: int, chunk: Chunk
    ) -> tuple[int, Chunk, "ExtractionResult | None", BaseException | None]:
        extraction = _cached_extraction(chunk, fingerprint)
        if extraction is not None:
            return index, chunk, extraction, None
        async with semaphore:
            try:
                result = await extract_from_chunk(chunk.content, runtime_settings)
            except BaseException as exc:
                return index, chunk, None, exc
            _store_extraction(chunk, fingerprint, result)
            return index, chunk, result, None

    # Fan out concurrently but preserve input order for deterministic
    # persistence below.
    raw_results = await asyncio.gather(
        *(extract_one(i, chunk) for i, chunk in enumerate(chunks))
    )
    raw_results.sort(key=lambda item: item[0])

    failed: list[tuple[int, Chunk, BaseException]] = []
    completed = 0
    for index, chunk, extraction, error in raw_results:
        if error is not None:
            failed.append((index, chunk, error))
            continue
        assert extraction is not None  # for type narrowing
        for ent in extraction.entities:
            entity = get_or_create_entity(ent.name, ent.type, ent.description)
            db.add(
                EntityMention(
                    id=uuid.uuid4(),
                    entity_id=entity.id,
                    chunk_id=chunk.id,
                    char_start=chunk.char_start,
                    char_end=chunk.char_end,
                )
            )
        for rel in extraction.relations:
            source = get_or_create_entity(rel.source)
            target = get_or_create_entity(rel.target)
            db.add(
                Relation(
                    id=uuid.uuid4(),
                    knowledge_base_id=kb_id,
                    source_entity_id=source.id,
                    target_entity_id=target.id,
                    relation_type=rel.type,
                    evidence_chunk_id=chunk.id,
                )
            )
            relation_count += 1
        completed += 1
        if progress_cb is not None:
            await progress_cb(10 + int(80 * completed / total))

    if failed:
        # Surface failures as a single error so operators can re-run; chunks
        # that did succeed have already been persisted via _store_extraction's
        # block_metadata cache.
        first_index, first_chunk, first_error = failed[0]
        raise GraphExtractionError(
            f"graph extraction failed for {len(failed)}/{len(chunks)} chunks; "
            f"first failure at index {first_index} chunk {first_chunk.id}: "
            f"{type(first_error).__name__}"
        ) from first_error

    await db.flush()
    if progress_cb is not None:
        await progress_cb(95)
    return {
        "chunks": len(chunks),
        "entities": len(entity_by_name),
        "relations": relation_count,
    }
