"""Minimal structured trace of one answered turn (G-11).

The trace explains an answer after the fact: the planned question and
subqueries, what each retrieval round returned with its ranks and scores,
which chunks were packed or dropped and why, how each claim was judged, and
how many model calls each purpose used.

It stores ids, ranks, scores and hashes. It never stores chunk or answer
text. The planned question and subqueries are the only free text; they are
redacted here, before anything leaves the engine.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from app.ingestion.redaction import redact_text_value
from app.rag.verifier import VerificationResult, split_cited_claims
from app.retrieval.vector_search import Candidate

TRACE_VERSION = 1


@dataclass(frozen=True)
class RetrievalRound:
    name: str  # initial | corrective
    queries: list[str]
    candidates: list[Candidate]
    lexical_anchors: list[str] = field(default_factory=list)


def _digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _redacted(text: str) -> str:
    return redact_text_value(text.strip())[0] if text and text.strip() else ""


def _score(value: Any) -> float | None:
    return round(float(value), 6) if isinstance(value, (int, float)) else None


def _candidate_row(rank: int, candidate: Candidate, query_index: dict[str, int]) -> dict[str, Any]:
    neighbor_of = getattr(candidate, "neighbor_of", None)
    return {
        "rank": rank,
        "chunk_id": str(candidate.chunk_id),
        "document_id": str(candidate.document_id),
        "version_id": str(candidate.document_version_id),
        # Keyed by subquery position: the query text itself is stored once,
        # redacted, in the round's ``queries``.
        "query_ranks": {
            str(query_index[query]): int(query_rank)
            for query, query_rank in (candidate.query_ranks or {}).items()
            if query in query_index
        },
        "vector_score": _score(candidate.vector_score),
        "keyword_score": _score(candidate.keyword_score),
        "fusion_score": _score(candidate.fusion_score),
        "rerank_score": _score(candidate.rerank_score),
        "neighbor_of": str(neighbor_of) if neighbor_of is not None else None,
    }


def _claims(answer: str, verification: VerificationResult) -> list[dict[str, Any]]:
    if verification.status not in {"supported", "partial"}:
        return []
    unsupported = {_digest(text) for text in verification.unsupported_claims}
    rows = []
    for claim in split_cited_claims(answer):
        digest = _digest(claim.text)
        rows.append({
            "sha256": digest,
            "citations": list(claim.citation_indexes),
            "verdict": "unsupported" if digest in unsupported else "supported",
        })
    return rows


def _safe_invocations(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "purpose": str(item.get("purpose") or ""),
                "capability": str(item.get("capability") or "llm"),
                "provider": item.get("provider"),
                "model": item.get("model"),
                "route_id": item.get("route_id"),
                "attempt": int(item.get("attempt") or 1),
                "status": str(item.get("status") or "completed"),
                "latency_ms": max(0, int(item.get("latency_ms") or 0)),
                "ttft_ms": round(float(item["provider_ttft_ms"]), 1)
                if isinstance(item.get("provider_ttft_ms"), (int, float))
                else None,
                "token_in": max(0, int(item.get("token_in") or 0)),
                "token_out": max(0, int(item.get("token_out") or 0)),
                "cost": round(float(item["cost"]), 6)
                if isinstance(item.get("cost"), (int, float))
                else None,
            }
        )
    return rows


def build_turn_trace(
    *,
    route: str,
    path: str,
    planned_question: str,
    question_resolution: str | None,
    rounds: list[RetrievalRound],
    packed: list[Candidate],
    dropped: list[tuple[Candidate, str]],
    answer: str,
    verification: VerificationResult,
    execution: dict[str, Any],
    stages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    retrieval = []
    for round_ in rounds:
        queries = list(dict.fromkeys(round_.queries))
        index = {query: position for position, query in enumerate(queries)}
        round_payload: dict[str, Any] = {
            "round": round_.name,
            "queries": [_redacted(query) for query in queries],
            "candidates": [
                _candidate_row(rank, candidate, index)
                for rank, candidate in enumerate(round_.candidates, start=1)
            ],
        }
        if round_.lexical_anchors:
            round_payload["lexical_anchors"] = [
                _redacted(anchor) for anchor in round_.lexical_anchors if anchor and anchor.strip()
            ]
        retrieval.append(round_payload)
    return {
        "trace_version": TRACE_VERSION,
        "route": route,
        "path": path,
        "question": {
            "planned": _redacted(planned_question),
            "resolution": question_resolution,
        },
        "retrieval": retrieval,
        "context": {
            "packed": [
                {"citation": position, "chunk_id": str(candidate.chunk_id),
                 "version_id": str(candidate.document_version_id)}
                for position, candidate in enumerate(packed, start=1)
            ],
            "dropped": [
                {"chunk_id": str(candidate.chunk_id), "reason": reason}
                for candidate, reason in dropped
            ],
        },
        "verification": {
            "status": verification.status,
            "reason": verification.reason,
            "coverage": verification.coverage,
            "mode": verification.verification_mode,
            "degraded_reason": verification.degraded_reason,
            "claims_total": verification.claims_total,
            "claims_supported": verification.claims_supported,
            "claims": _claims(answer, verification),
            "removed_claim_sha256": sorted(
                _digest(text) for text in verification.unsupported_claims
            ),
            "cited_chunk_ids": [str(candidate.chunk_id) for candidate in verification.citations],
        },
        "calls": {
            "model_calls": execution.get("model_calls"),
            "call_limit": execution.get("call_limit"),
            "by_purpose": dict(execution.get("calls_by_purpose") or {}),
            "corrections": execution.get("corrections", 0),
        },
        "total_latency_ms": max(0, int(execution.get("latency_ms") or 0)),
        "ttft_ms": round(float(execution["provider_ttft_ms"]), 1)
        if isinstance(execution.get("provider_ttft_ms"), (int, float))
        else None,
        "stages": list(stages or []),
        "invocations": _safe_invocations(execution.get("invocations")),
        "failover_count": len(execution.get("failover_events") or []),
        "failover_events": list(execution.get("failover_events") or []),
    }
