import uuid

from pydantic import BaseModel, ConfigDict


class RetrievalDebugRequest(BaseModel):
    query: str
    top_k: int | None = None


class CandidateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    knowledge_base_id: uuid.UUID
    seq: int
    score: float
    rerank_score: float
    vector_score: float
    keyword_score: float
    fusion_score: float
    heading_path: str
    page_from: int
    page_to: int
    snippet: str
    block_type: str = "text"
    asset_id: uuid.UUID | None = None
    source_ref: str = ""
    parser_name: str = "native"
    parse_confidence: float = 1.0
    bbox: dict | list[float] | None = None
    # Present when the chunk was added as a same-section neighbour of that hit.
    neighbor_of: uuid.UUID | None = None
