"""GraphRAG 检索:query → 种子实体 → 关系 N 跳邻域 → 汇集证据 chunk 作为候选。

LightRAG 式双层:local(种子实体直接提及的 chunk,权重更高)+ global(N 跳邻域实体提及
的 chunk 与关系证据 chunk)。纯函数 ``_seed_entities`` / ``_nhop`` 可独立单测;DB 读取按 KB
一次性取回 entities/relations/mentions,在 Python 侧匹配与遍历(规模可控,便于 fake-session 测试)。
"""
import logging
import uuid
from collections import defaultdict
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import isolated_read_session
from app.config import settings
from app.models.chunk import Chunk
from app.models.document import Document
from app.models.graph import Entity, EntityMention, Relation
from app.providers.resilience import retry_read_async
from app.retrieval.segmentation import segment
from app.retrieval.vector_search import Candidate, served_version_condition

logger = logging.getLogger(__name__)

_DEFAULT_MAX_HOPS = 2
_DEFAULT_SEED_LIMIT = 8


def _tokens(text: str) -> set[str]:
    return {token for token in segment(text or "").split() if len(token) >= 2}


def _seed_entities(query: str, entities: list[Entity], *, limit: int = _DEFAULT_SEED_LIMIT) -> list[Entity]:
    """按名字与 query 的词级重叠/子串匹配选种子实体(确定性、无需 embedding)。"""
    query_tokens = _tokens(query)
    query_text = query or ""
    scored: list[tuple[int, Entity]] = []
    for entity in entities:
        name = entity.name or ""
        if not name:
            continue
        overlap = len(query_tokens & _tokens(name))
        if name in query_text:
            overlap += 2
        if overlap > 0:
            scored.append((overlap, entity))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [entity for _, entity in scored[:limit]]


def _nhop(
    seed_ids: set[uuid.UUID], relations: list[Relation], max_hops: int
) -> set[uuid.UUID]:
    """从种子实体出发,沿关系(无向)做 N 跳,返回可达实体 id 集合。"""
    adjacency: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for relation in relations:
        adjacency[relation.source_entity_id].add(relation.target_entity_id)
        adjacency[relation.target_entity_id].add(relation.source_entity_id)

    reachable = set(seed_ids)
    frontier = set(seed_ids)
    for _ in range(max(0, max_hops)):
        nxt: set[uuid.UUID] = set()
        for node in frontier:
            nxt |= adjacency.get(node, set())
        nxt -= reachable
        if not nxt:
            break
        reachable |= nxt
        frontier = nxt
    return reachable


async def _load_entities(db: AsyncSession, kb_ids: list[uuid.UUID]) -> list[Entity]:
    return list(await db.scalars(select(Entity).where(Entity.knowledge_base_id.in_(kb_ids))))


async def _load_relations(db: AsyncSession, kb_ids: list[uuid.UUID]) -> list[Relation]:
    return list(await db.scalars(select(Relation).where(Relation.knowledge_base_id.in_(kb_ids))))


async def _load_mentions(db: AsyncSession, entity_ids: set[uuid.UUID]) -> list[EntityMention]:
    if not entity_ids:
        return []
    return list(
        await db.scalars(
            select(EntityMention)
            .join(Chunk, Chunk.id == EntityMention.chunk_id)
            .join(Document, Document.id == Chunk.document_id)
            .where(
                EntityMention.entity_id.in_(entity_ids),
                served_version_condition(),
            )
        )
    )


async def _load_chunks(db: AsyncSession, chunk_ids: set[uuid.UUID]) -> list[Chunk]:
    if not chunk_ids:
        return []
    return list(
        await db.scalars(
            select(Chunk)
            .join(Document, Document.id == Chunk.document_id)
            .where(
                Chunk.id.in_(chunk_ids),
                served_version_condition(),
            )
        )
    )


async def _bounded_graph_data(
    db: AsyncSession,
    query: str,
    kb_ids: list[uuid.UUID],
    *,
    runtime_settings: dict[str, Any],
    max_chunks: int,
    max_hops: int,
) -> tuple[list[Entity], list[Relation], list[EntityMention], list[Chunk]] | None:
    """Load only a bounded query neighborhood from PostgreSQL."""

    entity_limit = int(
        runtime_settings.get("graph_max_entities_per_kb", settings.graph_max_entities_per_kb)
    )
    relation_limit = int(
        runtime_settings.get("graph_max_relations_per_kb", settings.graph_max_relations_per_kb)
    )
    relation_query_limit = int(
        runtime_settings.get("graph_query_relation_limit", settings.graph_query_relation_limit)
    )
    entity_count = int(
        await db.scalar(select(func.count(Entity.id)).where(Entity.knowledge_base_id.in_(kb_ids)))
        or 0
    )
    relation_count = int(
        await db.scalar(
            select(func.count(Relation.id)).where(Relation.knowledge_base_id.in_(kb_ids))
        )
        or 0
    )
    if entity_count > entity_limit or relation_count > relation_limit:
        logger.warning(
            "GraphRAG degraded: graph exceeds beta limits entities=%s relations=%s",
            entity_count,
            relation_count,
        )
        return None

    query_terms = sorted(_tokens(query), key=len, reverse=True)[:12]
    if not query_terms:
        return ([], [], [], [])
    seed_stmt = (
        select(Entity)
        .where(
            Entity.knowledge_base_id.in_(kb_ids),
            or_(*(Entity.name.ilike(f"%{term}%") for term in query_terms)),
        )
        .limit(_DEFAULT_SEED_LIMIT * 4)
    )
    seed_pool = list(await db.scalars(seed_stmt))
    seeds = _seed_entities(query, seed_pool)
    if not seeds:
        return ([], [], [], [])

    seed_ids = {entity.id for entity in seeds}
    reachable = set(seed_ids)
    frontier = set(seed_ids)
    relations_by_id: dict[uuid.UUID, Relation] = {}
    for _ in range(max(0, max_hops)):
        if not frontier:
            break
        hop_relations = list(
            await db.scalars(
                select(Relation)
                .where(
                    Relation.knowledge_base_id.in_(kb_ids),
                    or_(
                        Relation.source_entity_id.in_(frontier),
                        Relation.target_entity_id.in_(frontier),
                    ),
                )
                .limit(max(1, relation_query_limit))
            )
        )
        next_frontier: set[uuid.UUID] = set()
        for relation in hop_relations:
            relations_by_id[relation.id] = relation
            next_frontier.add(relation.source_entity_id)
            next_frontier.add(relation.target_entity_id)
        next_frontier -= reachable
        reachable |= next_frontier
        frontier = next_frontier

    relations = list(relations_by_id.values())
    mention_limit = max(20, max_chunks * 20)
    mentions = list(
        await db.scalars(
            select(EntityMention)
            .join(Chunk, Chunk.id == EntityMention.chunk_id)
            .join(Document, Document.id == Chunk.document_id)
            .where(
                EntityMention.entity_id.in_(reachable),
                served_version_condition(),
            )
            .limit(mention_limit)
        )
    )
    chunk_ids = {mention.chunk_id for mention in mentions}
    chunk_ids.update(
        relation.evidence_chunk_id
        for relation in relations
        if relation.evidence_chunk_id
        and relation.source_entity_id in reachable
        and relation.target_entity_id in reachable
    )
    chunks = list(
        await db.scalars(
            select(Chunk)
            .join(Document, Document.id == Chunk.document_id)
            .where(
                Chunk.id.in_(chunk_ids),
                served_version_condition(),
            )
            .limit(max(1, max_chunks * 10))
        )
    ) if chunk_ids else []
    return seeds, relations, mentions, chunks


def _to_candidate(chunk: Chunk, score: float) -> Candidate:
    return Candidate(
        chunk_id=chunk.id,
        document_id=chunk.document_id,
        document_version_id=chunk.document_version_id,
        knowledge_base_id=chunk.knowledge_base_id,
        seq=chunk.seq,
        content=chunk.content,
        heading_path=chunk.heading_path,
        page_from=chunk.page_from,
        page_to=chunk.page_to,
        score=score,
        block_type=chunk.block_type,
        asset_id=chunk.asset_id,
        source_ref="graph",
        parser_name=chunk.parser_name,
        parse_confidence=chunk.parse_confidence,
        bbox=chunk.bbox,
    )


async def graph_search(
    db: AsyncSession,
    query: str,
    kb_ids: list[uuid.UUID] | None,
    *,
    runtime_settings: dict[str, Any] | None = None,
    max_chunks: int = 6,
    max_hops: int = _DEFAULT_MAX_HOPS,
) -> list[Candidate]:
    """图检索:返回与 query 实体邻域相关的证据 chunk 候选(按相关度降序、截断)。"""
    if not kb_ids:
        return []

    async def read_candidates() -> list[Candidate]:
        # The database-only graph traversal is safe to replay, but it must
        # never reuse a session invalidated by a broken database connection.
        async with isolated_read_session(db) as read_db:
            if isinstance(read_db, AsyncSession):
                bounded = await _bounded_graph_data(
                    read_db,
                    query,
                    kb_ids,
                    runtime_settings=runtime_settings or {},
                    max_chunks=max_chunks,
                    max_hops=max_hops,
                )
                if bounded is None:
                    return []
                seeds, relations, mentions, chunks = bounded
            else:
                entities = await _load_entities(read_db, kb_ids)
                seeds = _seed_entities(query, entities)
                relations = await _load_relations(read_db, kb_ids)
                mentions = []
                chunks = []
            if not seeds:
                return []
            seed_ids = {entity.id for entity in seeds}

            reachable = _nhop(seed_ids, relations, max_hops)

            if not mentions:
                mentions = await _load_mentions(read_db, reachable)
            # 每个 chunk 的相关度:被多少可达实体提及 + 是否提及种子实体(local 优先)。
            mention_count: dict[uuid.UUID, int] = defaultdict(int)
            seed_hit: dict[uuid.UUID, bool] = defaultdict(bool)
            for mention in mentions:
                mention_count[mention.chunk_id] += 1
                if mention.entity_id in seed_ids:
                    seed_hit[mention.chunk_id] = True

            chunk_ids: set[uuid.UUID] = set(mention_count)
            for relation in relations:
                if (
                    relation.evidence_chunk_id
                    and relation.source_entity_id in reachable
                    and relation.target_entity_id in reachable
                ):
                    chunk_ids.add(relation.evidence_chunk_id)

            if not chunks:
                chunks = await _load_chunks(read_db, chunk_ids)
            if not chunks:
                return []

            def score_of(chunk: Chunk) -> float:
                score = 0.4 + 0.1 * min(mention_count.get(chunk.id, 0), 4)
                if seed_hit.get(chunk.id):
                    score += 0.2
                return min(score, 0.95)

            ranked = sorted(chunks, key=lambda c: score_of(c), reverse=True)
            return [_to_candidate(chunk, score_of(chunk)) for chunk in ranked[:max_chunks]]

    return await retry_read_async(read_candidates)
