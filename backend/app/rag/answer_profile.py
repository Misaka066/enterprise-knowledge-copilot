"""Internal, versioned answer behavior; never accepted from HTTP settings."""

from dataclasses import dataclass


@dataclass(frozen=True)
class AnswerProfile:
    name: str
    prompt_version: str
    small_batch_verifier_tokens: int
    correction_last: bool


PROFILES = {
    "baseline-v3": AnswerProfile("baseline-v3", "rag-answer-v3", 1024, False),
    "candidate-v4": AnswerProfile("candidate-v4", "rag-answer-v4", 1024, True),
}

# Change only after the frozen comparison meets its recorded adoption gate, or
# on an explicit owner decision. candidate-v4 became the default on the owner's
# 2026-09-25 decision after batch 4 E8: multi-format dev false refusals 3 -> 1,
# holdout correctness 0.816 -> 0.898. It missed its recorded bar on one refusal
# worded outside the standard phrase (plan section 7.5).
DEFAULT_ANSWER_PROFILE = "candidate-v4"


def resolve_answer_profile(name: str | None = None) -> AnswerProfile:
    selected = DEFAULT_ANSWER_PROFILE if name is None else name
    if not isinstance(selected, str) or selected not in PROFILES:
        raise ValueError("unknown_answer_profile")
    return PROFILES[selected]
