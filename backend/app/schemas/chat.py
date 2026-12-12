import uuid
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.feedback import FeedbackCaseReporterOut


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: uuid.UUID | None = None
    question: str = Field(min_length=1, max_length=4000)
    knowledge_base_ids: list[uuid.UUID] | None = None

    @field_validator("question")
    @classmethod
    def strip_question(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("question must not be blank")
        return value

    @model_validator(mode="after")
    def fixed_scope_on_continuation(self) -> "ChatRequest":
        if self.conversation_id is not None and self.knowledge_base_ids is not None:
            raise ValueError("knowledge_base_ids cannot change an existing conversation")
        return self


class KnowledgeBaseSummary(BaseModel):
    id: uuid.UUID
    name: str


class CitationApplicabilityOut(BaseModel):
    """Business applicability of the cited document as of now (I-07)."""

    status: Literal["unspecified", "effective", "not_yet_effective", "expired", "superseded"]
    effective_from: date | None = None
    effective_until: date | None = None
    superseded_by_document_id: uuid.UUID | None = None


class CitationOut(BaseModel):
    citation_index: int | None = None
    order_verified: bool = False
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    chunk_id: uuid.UUID | None
    source_available: bool
    score: float
    rerank_score: float
    snippet: str
    page: int
    heading_path: str
    document_id: uuid.UUID
    filename: str
    version_no: int
    source_ref: str
    knowledge_base_id: uuid.UUID
    knowledge_base_name: str
    chunk_seq: int = 0
    # current: the cited version still serves the document; outdated: the
    # document moved on to a newer version; deleted: the source chunk or
    # document is gone and only the snapshot below remains (U-02).
    version_status: Literal["current", "outdated", "deleted"] = "current"
    current_version_no: int | None = None
    applicability: CitationApplicabilityOut | None = None
    # I-07: other documents cited by the same answer, still served today,
    # that look like versions of the same matter with no replacement link.
    possible_conflict_document_ids: list[uuid.UUID] = Field(default_factory=list)


class CitationContextBlockOut(BaseModel):
    """One block of the cited section, as indexed (already redacted)."""

    chunk_id: uuid.UUID
    seq: int
    block_type: str
    heading_path: str
    page_from: int
    page_to: int
    source_ref: str
    content: str
    cited: bool


class CitationContextOut(BaseModel):
    """What a reader may see to check one citation (U-02).

    ``context_available`` is false when only the snapshot stored with the
    answer can be shown: the source is gone (``source_deleted``) or the cited
    version is historical and not previewable by this reader
    (``historical_version``). ``blocks`` then holds nothing and ``snapshot``
    is the evidence. Original-file download stays owner-only.
    """

    citation_id: uuid.UUID
    message_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID | None
    filename: str
    version_no: int
    knowledge_base_id: uuid.UUID
    knowledge_base_name: str
    heading_path: str
    page: int
    source_ref: str
    snapshot: str
    version_status: Literal["current", "outdated", "deleted"]
    current_version_no: int | None = None
    applicability: CitationApplicabilityOut | None = None
    context_available: bool
    unavailable_reason: Literal["", "source_deleted", "historical_version"] = ""
    blocks: list[CitationContextBlockOut] = []
    more_before: bool = False
    more_after: bool = False
    can_open_preview: bool = False
    can_download_original: bool = False


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    conversation_id: uuid.UUID
    role: str
    message_kind: Literal["chat", "task"] = "chat"
    agent_run_id: uuid.UUID | None = None
    content: str
    token_in: int
    token_out: int
    cost: float
    latency_ms: int
    confidence: float | None
    verification_status: Literal["supported", "partial", "unsupported"] | None = None
    verification_reason: str | None = None
    verification_mode: Literal["llm_batch", "dev_rules", "citation_only", "not_run"] | None = None
    created_at: datetime
    citations: list[CitationOut] = Field(default_factory=list)
    # The reporter's view of the intake case opened for this turn (O-02):
    # status and the handler's reply only, never handler notes.
    feedback_case: FeedbackCaseReporterOut | None = None


class ConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    knowledge_base_id: uuid.UUID | None
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    title: str
    created_at: datetime
    updated_at: datetime
    knowledge_bases: list[KnowledgeBaseSummary] = Field(default_factory=list)
    messages: list[MessageOut] = Field(default_factory=list)


class ConversationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=80)

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("title must not be blank")
        return value


class MetricRatio(BaseModel):
    """A rate that always travels with its numerator and denominator; ``rate``
    is null (not 0) when nothing was measured."""

    numerator: int = 0
    denominator: int = 0
    rate: float | None = None


class MetricWindow(BaseModel):
    date_from: date | None = None
    date_to: date | None = None


class ResolutionBreakdown(BaseModel):
    """Where every answer in the window stands, one bucket per answer.

    An answer without any feedback stays ``unknown``: silence is never
    counted as success.
    """

    answers: int = 0
    resolved: int = 0  # intake case closed after a passed regression
    reported_unresolved: int = 0  # intake case still open (any non-terminal status)
    dismissed: int = 0
    rated_useful: int = 0
    rated_not_useful: int = 0  # thumbs-down without a comment: no case
    unknown: int = 0


class FeedbackCoverage(BaseModel):
    answers: int = 0
    ratings: int = 0
    reports: int = 0
    # Answers that received at least one rating or report / answers.
    covered: int = 0
    rate: float | None = None


class BusinessOutcome(BaseModel):
    """Outcome of task runs as far as an external system confirmed it: a
    ticket the adapter reports resolved/closed counts, an open ticket stays
    open, a completed run without a ticket record is unknown."""

    runs: int = 0
    completed_runs: int = 0
    confirmed_resolved: int = 0
    open: int = 0
    unknown: int = 0


class ExperienceMetricsOut(BaseModel):
    workspace_id: uuid.UUID
    window: MetricWindow = Field(default_factory=MetricWindow)
    question_count: int
    # O-03: named for what is measured. Verified means the citation verifier
    # accepted the answer, not that the business question was answered.
    verified_answer_rate: MetricRatio = Field(default_factory=MetricRatio)
    no_context: MetricRatio = Field(default_factory=MetricRatio)
    helpful: MetricRatio = Field(default_factory=MetricRatio)
    feedback_coverage: FeedbackCoverage = Field(default_factory=FeedbackCoverage)
    resolution: ResolutionBreakdown = Field(default_factory=ResolutionBreakdown)
    agent_execution_success: MetricRatio = Field(default_factory=MetricRatio)
    business_outcome: BusinessOutcome = Field(default_factory=BusinessOutcome)
    median_latency_ms: int
    pending_approval_count: int


class MessageTraceOut(BaseModel):
    """G-11: how one answer was produced. Ids, ranks, scores and hashes only."""

    model_config = ConfigDict(from_attributes=True)

    message_id: uuid.UUID
    trace_version: int
    trace: dict[str, Any]
    created_at: datetime
    expires_at: datetime
