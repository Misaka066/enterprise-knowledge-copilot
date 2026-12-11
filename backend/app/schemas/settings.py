import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class FallbackRouteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: uuid.UUID
    model: str = Field(min_length=1, max_length=256)

    @field_validator("model")
    @classmethod
    def _strip_model(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("fallback model must not be blank")
        return cleaned


class FallbackRouteOut(BaseModel):
    connection_id: uuid.UUID
    model: str


class RedactionAllowlistIn(BaseModel):
    """Corporate contact details redaction keeps verbatim (Q-01)."""

    model_config = ConfigDict(extra="forbid")

    email_domains: list[str] = Field(default_factory=list, max_length=100)
    ip_cidrs: list[str] = Field(default_factory=list, max_length=100)
    phone_numbers: list[str] = Field(default_factory=list, max_length=100)
    service_accounts: list[str] = Field(default_factory=list, max_length=100)


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    llm_provider: str | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_max_output_tokens: int | None = Field(default=None, ge=256, le=16384)
    llm_connection_id: uuid.UUID | None = None
    llm_fallback_routes: list[FallbackRouteIn] | None = Field(default=None, max_length=5)
    llm_pricing_mode: Literal["catalog", "custom"] | None = None
    llm_input_cost_per_million: float | None = Field(default=None, ge=0)
    llm_output_cost_per_million: float | None = Field(default=None, ge=0)
    router_provider: Literal["", "dev", "openai", "ollama"] | None = None
    router_base_url: str | None = Field(default=None, max_length=512)
    router_model: str | None = Field(default=None, max_length=256)
    embedding_provider: str | None = None
    embedding_base_url: str | None = None
    embedding_model: str | None = None
    embedding_connection_id: uuid.UUID | None = None
    vector_top_k: int | None = None
    keyword_top_k: int | None = None
    rrf_k: int | None = None
    fusion_method: Literal["rrf", "convex"] | None = None
    fusion_vector_alpha: float | None = Field(default=None, ge=0.0, le=1.0)
    fts_index_mode: Literal["legacy_contextual", "weighted_clean"] | None = None
    keyword_search_mode: Literal["legacy_ts_rank", "bm25_section"] | None = None
    keyword_section_weight: float | None = Field(default=None, ge=0.0, le=0.8)
    keyword_doc_weight: float | None = Field(default=None, ge=0.0, le=0.3)
    embedding_context_mode: Literal["legacy_excerpt", "clean_heading"] | None = None
    enable_lexical_anchor_expansion: bool | None = None
    verifier_model: str | None = Field(default=None, max_length=256)
    numbered_steps_complete: bool | None = None
    verifier_checks_conditions: bool | None = None
    rerank_top_k: int | None = None
    rerank_pool_size: int | None = Field(default=None, ge=0, le=100)
    rerank_input: Literal["content", "heading_content"] | None = None
    rerank_fusion_mode: Literal["replace", "rrf_blend"] | None = None
    rerank_provider: str | None = None
    rerank_base_url: str | None = None
    rerank_model: str | None = None
    rerank_connection_id: uuid.UUID | None = None
    rerank_fallback_routes: list[FallbackRouteIn] | None = Field(default=None, max_length=5)
    enable_query_rewrite: bool | None = None
    enable_verifier: bool | None = None
    enable_llm_contextualizer: bool | None = None
    enable_agentic: bool | None = None
    enable_graphrag: bool | None = None
    graph_auto_build: bool | None = None
    enable_regenerate: bool | None = None
    parser_profile: str | None = None
    vision_provider: str | None = None
    ocr_provider: str | None = None
    vision_connection_id: uuid.UUID | None = None
    ocr_connection_id: uuid.UUID | None = None
    enable_vision_fallback: bool | None = None
    max_vision_calls_per_document: int | None = None
    max_generation_context_chunks: int | None = None
    neighbor_expansion_chunks: int | None = Field(default=None, ge=0, le=20)
    max_daily_model_cost: float | None = Field(default=None, ge=0)
    assistant_entry_mode: Literal["auto", "explicit"] | None = None
    redaction_allowlist: RedactionAllowlistIn | None = None


class SettingsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    llm_provider: str
    llm_base_url: str
    llm_api_key_set: bool
    llm_model: str
    llm_max_output_tokens: int
    llm_connection_id: uuid.UUID | None
    llm_fallback_routes: list[FallbackRouteOut] = Field(default_factory=list)
    llm_pricing_mode: Literal["catalog", "custom"]
    llm_input_cost_per_million: float
    llm_output_cost_per_million: float
    router_provider: str = ""
    router_base_url: str = ""
    router_api_key_set: bool = False
    router_model: str = ""
    embedding_provider: str
    embedding_base_url: str
    embedding_api_key_set: bool
    embedding_model: str
    embedding_connection_id: uuid.UUID | None
    embedding_dim: int
    vector_top_k: int
    keyword_top_k: int
    rrf_k: int
    fusion_method: str = "convex"
    fusion_vector_alpha: float = 0.7
    fts_index_mode: str = "weighted_clean"
    keyword_search_mode: str = "bm25_section"
    keyword_section_weight: float = 0.35
    keyword_doc_weight: float = 0.12
    embedding_context_mode: str = "legacy_excerpt"
    enable_lexical_anchor_expansion: bool = True
    verifier_model: str = ""
    numbered_steps_complete: bool = False
    verifier_checks_conditions: bool = False
    rerank_top_k: int
    rerank_pool_size: int = 24
    rerank_input: str = "heading_content"
    rerank_fusion_mode: str = "rrf_blend"
    rerank_provider: str
    rerank_base_url: str
    rerank_api_key_set: bool
    rerank_model: str
    rerank_connection_id: uuid.UUID | None
    rerank_fallback_routes: list[FallbackRouteOut] = Field(default_factory=list)
    enable_query_rewrite: bool
    enable_verifier: bool
    enable_llm_contextualizer: bool
    enable_agentic: bool
    enable_graphrag: bool
    graph_auto_build: bool
    enable_regenerate: bool
    parser_profile: str
    vision_provider: str
    ocr_provider: str
    vision_connection_id: uuid.UUID | None
    ocr_connection_id: uuid.UUID | None
    enable_vision_fallback: bool
    max_vision_calls_per_document: int
    max_generation_context_chunks: int
    neighbor_expansion_chunks: int = 0
    max_daily_model_cost: float
    budget_date: str
    daily_model_cost_spent: float
    daily_model_cost_reserved: float
    daily_model_cost_remaining: float
    assistant_entry_mode: Literal["auto", "explicit"]
    redaction_allowlist: dict[str, list[str]] = Field(default_factory=dict)
