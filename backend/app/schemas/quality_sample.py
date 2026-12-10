import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict


class QualitySampleOut(BaseModel):
    """One sampled answer and its independent scores (Q-12). Redacted snapshot."""

    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    created_at: datetime
    sample_date: date
    status: str
    workspace_id: uuid.UUID
    knowledge_base_id: uuid.UUID | None
    message_id: uuid.UUID | None
    question_text: str
    answer_text: str
    citations: list
    judge_provider: str
    judge_model: str
    scores: dict
    low_score: bool
    low_score_reasons: list
    error_code: str | None
    judge_cost: float | None
    feedback_case_id: uuid.UUID | None
    expires_at: datetime
