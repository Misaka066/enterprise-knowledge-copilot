import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

FeedbackKind = Literal["answer_rating", "issue_report"]
FeedbackRating = Literal["useful", "not_useful"]
# Structured reasons for unresolved turns. Free text stays in ``comment``.
IssueReportReason = Literal[
    "wrong_refusal",  # 应该有相关资料，却被拒答
    "missing_knowledge",  # 资料确实缺失，需要补充
    "partial_answer",  # 只回答了一部分
    "system_error",  # 系统或模型故障，仍需要答案
]


class FeedbackCreate(BaseModel):
    message_id: uuid.UUID
    kind: FeedbackKind = "answer_rating"
    rating: FeedbackRating | None = None
    reason: IssueReportReason | Literal[""] = ""
    comment: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def _validate_kind_fields(self) -> "FeedbackCreate":
        if self.kind == "answer_rating":
            if self.rating is None:
                raise ValueError("answer_rating requires rating")
            if self.reason:
                raise ValueError("answer_rating does not accept reason")
        else:
            if not self.reason:
                raise ValueError("issue_report requires reason")
            if self.rating is not None:
                raise ValueError("issue_report does not accept rating")
        return self


class FeedbackCaseReporterOut(BaseModel):
    """What the reporter sees next to their own message: status and reply only."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: str
    user_visible_reply: str = ""
    replied_at: datetime | None = None
    updated_at: datetime


class FeedbackOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    message_id: uuid.UUID
    user_id: uuid.UUID
    kind: str = "answer_rating"
    rating: str | None = None
    reason: str = ""
    comment: str
    created_at: datetime
    # The intake case opened for this report (O-02), when one was warranted.
    case: FeedbackCaseReporterOut | None = None


FeedbackCaseStatus = Literal[
    "open", "triaged", "in_progress", "fixed", "regression_failed", "resolved", "dismissed"
]
FeedbackCaseCategory = Literal[
    "", "missing_knowledge", "wrong_answer", "retrieval_miss", "wrong_refusal", "system_failure", "other"
]
RegressionMode = Literal["answer", "retrieval"]


class FeedbackCaseCitationOut(BaseModel):
    citation_index: int | None = None
    """Locator of a source the reported answer cited; never the source text."""

    document_id: uuid.UUID | None = None
    document_version_id: uuid.UUID | None = None
    knowledge_base_id: uuid.UUID | None = None
    chunk_id: uuid.UUID | None = None
    filename: str = ""
    version_no: int = 0
    page: int = 0
    heading_path: str = ""
    source_ref: str = ""
    chunk_seq: int = 0


class FeedbackCaseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    knowledge_base_id: uuid.UUID | None
    scope_knowledge_base_ids: list[uuid.UUID] = Field(default_factory=list)
    conversation_id: uuid.UUID | None
    message_id: uuid.UUID | None
    reporter_id: uuid.UUID | None
    source_kind: str
    reporter_reason: str
    reporter_comment: str
    question_text: str
    # What a regression re-asks; ``needs_completion`` means a handler must
    # write it before a regression or evaluation case can run (W-03).
    regression_question: str = ""
    regression_question_source: str = "original"
    answer_text: str
    verification_status: str | None
    verification_reason: str | None
    citations: list[FeedbackCaseCitationOut] = Field(default_factory=list)
    status: str
    category: str
    assignee_id: uuid.UUID | None
    linked_document_version_id: uuid.UUID | None
    # The fix is this document at ``linked_min_version_no`` or later (W-04).
    linked_document_id: uuid.UUID | None = None
    linked_min_version_no: int | None = None
    fix_changed_at: datetime | None = None
    fix_changed_reason: str | None = None
    linked_eval_question_id: uuid.UUID | None
    linked_eval_knowledge_base_id: uuid.UUID | None = None
    linked_document_knowledge_base_id: uuid.UUID | None = None
    regression_status: str
    regression_detail: dict[str, Any] | None
    regression_at: datetime | None
    handler_note: str
    user_visible_reply: str
    replied_at: datetime | None
    resolved_at: datetime | None
    created_at: datetime
    updated_at: datetime
    # handler: may edit, transition and run regression; kb_owner: read only.
    viewer_role: Literal["handler", "kb_owner"] = "handler"


class FeedbackCaseUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: FeedbackCaseCategory | None = None
    assignee_id: uuid.UUID | None = None
    linked_document_version_id: uuid.UUID | None = None
    regression_question: str | None = Field(default=None, max_length=2000)
    handler_note: str | None = Field(default=None, max_length=4000)
    user_visible_reply: str | None = Field(default=None, max_length=2000)


class FeedbackCaseTransition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: FeedbackCaseStatus
    reason: str = Field(default="", max_length=1000)
    user_visible_reply: str | None = Field(default=None, max_length=2000)


class FeedbackCaseRegressionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: RegressionMode = "answer"


class FeedbackCaseEvalQuestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    knowledge_base_id: uuid.UUID | None = None
