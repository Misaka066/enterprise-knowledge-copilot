"""Preserve query representatives when selecting a bounded evidence context."""

import uuid

from app.retrieval.vector_search import Candidate


def ranked_for_query(candidates: list[Candidate], query: str) -> list[Candidate]:
    """Order a query's candidates by fused rank, retaining current order for ties."""
    return sorted(
        (candidate for candidate in candidates if query in candidate.query_ranks),
        key=lambda candidate: candidate.query_ranks[query],
    )


def prioritize_query_coverage(
    candidates: list[Candidate], queries: list[str]
) -> list[Candidate]:
    """Place one distinct representative per query before the remaining ranking.

    A representative only records where a chunk was retrieved; it does not
    establish that its content answers the query. Single-query retrieval keeps
    the supplied ranking, including any remote rerank ordering.
    """
    cleaned = list(dict.fromkeys(query.strip() for query in queries if query.strip()))
    if len(cleaned) < 2:
        return list(candidates)

    prioritized: list[Candidate] = []
    seen: set[uuid.UUID] = set()
    for query in cleaned:
        for candidate in ranked_for_query(candidates, query):
            if candidate.chunk_id in seen:
                continue
            prioritized.append(candidate)
            seen.add(candidate.chunk_id)
            break
    prioritized.extend(candidate for candidate in candidates if candidate.chunk_id not in seen)
    return prioritized
