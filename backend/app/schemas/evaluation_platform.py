import uuid
from typing import Literal
from pydantic import BaseModel, Field, ConfigDict, field_validator, model_validator
from app.evaluation.quality import EvaluationConfig, normalize_case


class DatasetInput(BaseModel):
    knowledge_base_id: uuid.UUID
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["rag", "agent_contract", "agent", "mixed"] = "rag"
    draft_cases: list[dict] = Field(default_factory=list, max_length=1000)
    copy_live: bool = False
    evaluation_config: EvaluationConfig = Field(default_factory=EvaluationConfig)


    @field_validator("draft_cases")
    @classmethod
    def validate_cases(cls, cases):
        from app.evaluation.anchors import normalize_anchors
        normalized = []
        for index, raw in enumerate(cases):
            try:
                case = normalize_case(raw)
                for key in ("case_id", "question", "question_type", "expected_answer", "split"):
                    if key in case and case[key] is not None and not isinstance(case[key], str):
                        raise ValueError(f"{key}: string required")
                if case.get("expected_doc_id") is not None:
                    case["expected_doc_id"] = str(uuid.UUID(str(case["expected_doc_id"])))
                for key in ("expected_chunk_ids", "evidence_anchors"):
                    value = case.get(key)
                    if value is not None and not isinstance(value, list):
                        raise ValueError(f"{key}: list required")
                if any(not isinstance(v, str) for v in case.get("expected_chunk_ids") or []):
                    raise ValueError("expected_chunk_ids: strings required")
                if "evidence_anchors" in case:
                    case["evidence_anchors"] = normalize_anchors(case["evidence_anchors"])
                if case.get("knowledge_mode") is not None and case["knowledge_mode"] not in {"empty_fixture", "snapshot"}:
                    raise ValueError("invalid_knowledge_mode")
                if "tool_faults" in case and case["tool_faults"] is not None:
                    if not isinstance(case["tool_faults"], list) or any(not isinstance(f, dict) for f in case["tool_faults"]):
                        raise ValueError("tool_faults: object list required")
                for turn in case.get("turns") or []:
                    if isinstance(turn, dict):
                        if "evidence_anchors" in turn:
                            turn["evidence_anchors"] = normalize_anchors(turn["evidence_anchors"])
                        if turn.get("knowledge_mode") is not None and turn["knowledge_mode"] not in {"empty_fixture", "snapshot"}:
                            raise ValueError("invalid_knowledge_mode")
                        if "tool_faults" in turn and turn["tool_faults"] is not None:
                            if not isinstance(turn["tool_faults"], list) or any(not isinstance(f, dict) for f in turn["tool_faults"]):
                                raise ValueError("tool_faults: object list required")
                for rubric_key in ("rubric", "scoring_rubric"):
                    if case.get(rubric_key) is None:
                        continue
                    rubric = case[rubric_key]
                    if not isinstance(rubric, dict):
                        raise ValueError("rubric: object required")
                    for key in ("required", "optional", "forbidden"):
                        if key in rubric and (not isinstance(rubric[key], list) or any(not isinstance(v, str) for v in rubric[key])):
                            raise ValueError(f"rubric.{key}: string list required")
                normalized.append(case)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"draft_cases[{index}]: {exc}") from exc
        return normalized


class PublishInput(BaseModel):
    snapshot_id: uuid.UUID | None = None


class TaskInput(BaseModel):
    dataset_version_id: uuid.UUID
    snapshot_id: uuid.UUID | None = None
    max_cost_usd: float = Field(gt=0, le=100)
    run_generation: bool = False
    baseline_run_id: uuid.UUID | None = None
    budget_domain_id: uuid.UUID | None = None
    purpose: Literal["development", "acceptance"] = "development"
    case_ids: list[str] | None = Field(default=None, min_length=1, max_length=1000)


class PolicyInput(BaseModel):
    knowledge_base_id: uuid.UUID
    version_id: uuid.UUID
    snapshot_id: uuid.UUID | None = None
    baseline_run_id: uuid.UUID | None = None
    enabled: bool = False
    triggers: list[Literal["knowledge", "configuration", "deployment"]] = Field(
        default_factory=list
    )
    max_cost_usd: float = Field(gt=0, le=100)
    run_generation: bool = False


class CIArtifactCase(BaseModel):
    case_id: str = Field(min_length=1, max_length=200)
    kind: str = Field(max_length=64)
    status: Literal['passed', 'failed', 'skipped', 'error']


class CIObservedMetric(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    scored: int = Field(ge=0)
    unscored: int | None = Field(default=None, ge=0)
    coverage: float | None = Field(default=None, ge=0, le=1)


class CIObservations(BaseModel):
    planned_cases: int | None = Field(default=None, ge=0)
    observed_cases: int | None = Field(default=None, ge=0)
    metrics: dict[str, CIObservedMetric] = Field(default_factory=dict)


class CIArtifact(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    status: Literal['passed', 'failed']
    suite: dict[str, str]
    run_id: str = Field(min_length=1, max_length=200)
    metrics: dict[str, float | None] = Field(default_factory=dict)
    cases: list[CIArtifactCase] = Field(default_factory=list, max_length=1000)
    metric_observations: CIObservations = Field(default_factory=CIObservations)


class CIImportInput(BaseModel):
    knowledge_base_id: uuid.UUID
    report: CIArtifact


class BudgetDomainInput(BaseModel):
    workspace_id: uuid.UUID
    name: str = Field(min_length=1, max_length=200)
    cap_usd: float = Field(default=100, gt=0, le=100)
    acceptance_reserve_usd: float = Field(default=30, ge=0, le=100)

    @model_validator(mode="after")
    def reserve_within_cap(self):
        if self.acceptance_reserve_usd > self.cap_usd:
            raise ValueError("reserve_exceeds_cap")
        return self


class PromptRevisionInput(BaseModel):
    knowledge_base_id: uuid.UUID
    name: str = Field(min_length=1, max_length=200)
    module: Literal["generation", "verification", "planning"]
    content: str = Field(min_length=1, max_length=16000)


class ExperimentVariant(BaseModel):
    label: Literal["A", "B"]
    parameters: dict = Field(default_factory=dict)
    prompt_revision_id: uuid.UUID | None = None


class ExperimentInput(BaseModel):
    knowledge_base_id: uuid.UUID
    name: str = Field(min_length=1, max_length=200)
    dataset_version_id: uuid.UUID
    snapshot_id: uuid.UUID | None = None
    budget_domain_id: uuid.UUID
    mode: Literal["end_to_end", "replay"] = "end_to_end"
    module: Literal["retrieval", "rerank", "generation", "verification", "planning", "memory"]
    variants: list[ExperimentVariant] = Field(min_length=2, max_length=2)
    repeats: int = Field(default=1, ge=1, le=3)
    max_cost_usd: float = Field(gt=0, le=100)
    purpose: Literal["development", "acceptance"] = "development"
    source_task_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def paired_variants(self):
        if {v.label for v in self.variants} != {"A", "B"}:
            raise ValueError("experiment_requires_A_and_B")
        if self.mode == "replay" and not self.source_task_id:
            raise ValueError("replay_source_required")
        return self


class ReviewInput(BaseModel):
    case_id: str = Field(min_length=1, max_length=200)
    quality: dict
    reason: str = Field(min_length=1, max_length=2000)


class IssueInput(BaseModel):
    case_id: str = Field(min_length=1, max_length=200)
    category: Literal["knowledge", "reasoning", "engineering", "evaluation"]
    assignee_id: uuid.UUID | None = None
    note: str = Field(default="", max_length=4000)


class IssueUpdate(BaseModel):
    status: Literal["open", "in_progress", "fixed", "resolved", "dismissed"]
    fix: dict = Field(default_factory=dict)
    regression_task_id: uuid.UUID | None = None
    note: str = Field(default="", max_length=4000)


class SamplingPolicyInput(BaseModel):
    knowledge_base_id: uuid.UUID
    enabled: bool = False
    target_size: int = Field(default=100, ge=100, le=1000)
    dataset_id: uuid.UUID | None = None
