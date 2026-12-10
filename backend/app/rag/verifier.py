"""Grounded-answer verification with one bounded batch model request."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from app.evaluation.verifier_diagnostics import record_verifier_diagnostic
from app.observability.budget import PURPOSE_OUTPUT_TOKEN_CAPS, ModelBudgetExceededError
from app.observability.execution_meter import ExecutionCallLimitError
from app.providers.gateway import get_llm
from app.rag.answer_profile import resolve_answer_profile
from app.rag.claim_split import split_answer_lines, split_claim_segments
from app.rag.generator import FALLBACK_NO_CONTEXT, FALLBACK_NOT_GROUNDED, align_citations
from app.retrieval.vector_search import Candidate

SupportStatus = Literal["supported", "partial", "unsupported"]
CoverageStatus = Literal["complete", "partial", "not_answered"]
VerificationMode = Literal["llm_batch", "dev_rules", "citation_only", "not_run"]

NO_CONTEXT_REASON = "no_context"
ANSWER_NOT_GROUNDED_REASON = "answer_not_grounded"
COVERAGE_INCOMPLETE_REASON = "coverage_incomplete"
MISSING_OR_INVALID_CITATION_REASON = "missing_or_invalid_citation"
VERIFIER_UNAVAILABLE_REASON = "verifier_unavailable"
VERIFIER_UNAVAILABLE_MESSAGE = "答案引用核验暂时不可用，请稍后重试。本轮未交付未经核验的答案。"
# Degraded reason only: the verdict stays verifier_unavailable for every
# consumer, while traces can tell a cut-off response from a failed call.
VERIFIER_TRUNCATED_REASON = "verifier_output_truncated"

_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)
_CITATION_RE = re.compile(r"\[(\d+)\]")
# Both Chinese word orders ("知识库中未找到……" / "未在知识库中找到……") and
# English KB-scoped refusal phrasings count as evidence-gap statements.
# Anchoring English matches on KB/snippet/context sources or explicit
# "insufficient evidence to answer/determine" prevents false positives on
# factual policy rules like "special characters are not required".
_EN_KB_SOURCE = (
    r"(?:knowledge\s+base(?:\s+(?:snippets?|excerpts?|documents?|entries|context))?"
    r"|(?:provided|given|retrieved|candidate|available)\s+"
    r"(?:snippets?|excerpts?|context|documents?|materials?|sources?|evidence))"
)
_EVIDENCE_GAP_RE = re.compile(
    r"(?:(?:知识库|给定片段|候选证据).{0,24}(?:未|没有)(?:找到|提供|包含|说明|明确|支持))"
    r"|(?:(?:未|没有)在(?:知识库|给定片段|候选证据)中?(?:找到|提供|包含|说明|明确|支持))"
    r"|(?:(?:依据|证据)(?:不足|不充分))"
    r"|(?:无法基于(?:知识库|证据))"
    rf"|(?:{_EN_KB_SOURCE}.{{0,32}}\b(?:do(?:es)?\s+not|don't|doesn't|did\s+not|cannot|can't|fails?\s+to)\s+"
    r"(?:contain|provide|include|mention|specify|state|support|cover|address|confirm)\b)"
    rf"|(?:\b(?:not\s+(?:found|mentioned|specified|provided|included|stated|covered)|no\s+(?:sufficient\s+)?(?:evidence|information|basis|details?))\b.{{0,32}}\bin\s+(?:the\s+)?{_EN_KB_SOURCE})"
    rf"|(?:in\s+(?:the\s+)?{_EN_KB_SOURCE}.{{0,32}}\b(?:no|not\s+enough|insufficient)\s+(?:sufficient\s+)?(?:evidence|information|basis|details?)\b)"
    r"|(?:\b(?:no|not\s+enough|insufficient|lack(?:s|ing)?)\s+(?:sufficient\s+)?(?:evidence|information|basis)\b.{0,32}\bto\s+(?:answer|determine|confirm|support|verify)\b)"
    rf"|(?:\b(?:cannot|can't|unable\s+to)\s+(?:answer|determine|confirm|verify|conclude)\b.{{0,48}}\b(?:based\s+on|from)\s+(?:the\s+)?{_EN_KB_SOURCE})",
    re.IGNORECASE,
)
_MAX_CLAIMS = 12
# D-09 B: with ``numbered_steps_complete`` the numbered step lines count
# against their own limit, and the remaining claims against ``_MAX_CLAIMS``.
_MAX_STEP_CLAIMS = 20
_NUMBERED_STEP_RE = re.compile(r"^\s*(?:\d{1,3}[.)、．]|[（(]\d{1,3}[)）])")
_CONDITIONS_INSTRUCTION = (
    "若所引证据给出了结论成立的前提、条件或例外，而断言省略了它们，使结论比证据更绝对，"
    "该断言判 partial，并在 reason 里写明遗漏的条件。"
)
# Evidence that only says what something is for does not rule other uses out.
# Without this the verifier accepted "no, the VPN is only for internal
# services" to a question the knowledge base never answers (4 of 8 drafts of
# the 1.2.0 personal-banking refusal case, 2026-09-25).
VERIFIER_PROMPT_VERSION = "rag-verifier-v2"
_INFERENCE_RULE = (
    "断言中的排他或规范性结论（仅、只能、不能、不得、禁止、不应、可以、允许、必须、不属于等）"
    "必须由所引证据明确写出，或由证据明确列出的条件、门槛直接判定（例如证据写明满足某条件"
    "才可申请，用户情形不满足即不能申请）。证据只说明某事物的用途、适用范围或可以做什么时，"
    "据此推出其他做法被禁止、不允许、仅限于此或不属于该范围，属于推断，该断言判 unsupported。"
)
_LARGE_BATCH_VERIFIER_TOKENS = 2048
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Claim:
    index: int
    text: str
    citation_indexes: tuple[int, ...]


@dataclass
class VerificationResult:
    answer: str
    supported: bool
    status: SupportStatus
    confidence: float
    citations: list[Candidate]
    reason: str
    claims_total: int = 0
    claims_supported: int = 0
    coverage: CoverageStatus | None = None
    verification_mode: VerificationMode = "citation_only"
    degraded_reason: str | None = None
    unsupported_claims: list[str] = field(default_factory=list)
    missing_questions: list[str] = field(default_factory=list)


def _fallback_result(
    status: SupportStatus,
    confidence: float,
    reason: str,
    *,
    claims_total: int = 0,
    claims_supported: int = 0,
    coverage: CoverageStatus | None = None,
    verification_mode: VerificationMode = "citation_only",
    degraded_reason: str | None = None,
    answer: str = FALLBACK_NOT_GROUNDED,
    unsupported_claims: list[str] | None = None,
    missing_questions: list[str] | None = None,
) -> VerificationResult:
    return VerificationResult(
        answer=answer,
        supported=False,
        status=status,
        confidence=confidence,
        citations=[],
        reason=reason,
        claims_total=claims_total,
        claims_supported=claims_supported,
        coverage=coverage,
        verification_mode=verification_mode,
        degraded_reason=degraded_reason,
        unsupported_claims=list(unsupported_claims or []),
        missing_questions=list(missing_questions or []),
    )


PARTIAL_GAP_WITH_QUESTIONS = "本轮尚未确认以下问题的充分依据："
PARTIAL_GAP_GENERIC = "其余内容本轮未能确认充分依据，已略去。"


@dataclass(frozen=True)
class PartialAnswer:
    answer: str
    citations: list[Candidate]
    retained_claims: int


def retain_supported_claims(
    answer: str,
    candidates: list[Candidate],
    verification: VerificationResult,
) -> PartialAnswer | None:
    """Keep only the claims the batch verifier supported and state the gap.

    Returns ``None`` unless the verifier judged the answer partial with at
    least one supported claim. Retained claims keep their original wording;
    citation numbers are renumbered by first appearance so ``[n]`` always maps
    to ``citations[n-1]`` of the returned list. Unsupported claim text is never
    reproduced, only the verifier's missing sub-questions are listed.
    """

    if (
        verification.status != "partial"
        or verification.verification_mode not in {"llm_batch", "dev_rules"}
        or verification.claims_supported < 1
    ):
        return None
    unsupported = {claim.strip() for claim in verification.unsupported_claims if claim.strip()}
    renumbered: dict[int, int] = {}
    aligned: list[Candidate] = []
    retained_claims = 0
    output_lines: list[str] = []
    lines = split_answer_lines(answer)
    table_heads: dict[int, list[str]] = {}
    for line in lines:
        if line.kind in {"table_header", "table_separator"} and line.table is not None:
            table_heads.setdefault(line.table, []).append(line.raw.strip())
    emitted_tables: set[int] = set()
    for line in lines:
        kept: list[str] = []
        for segment in line.segments:
            if segment.text in unsupported:
                continue
            if _EVIDENCE_GAP_RE.search(segment.text):
                continue
            indexes = segment.citation_indexes
            valid = [index for index in indexes if 1 <= index <= len(candidates)]
            if not valid or len(valid) != len(indexes):
                continue
            for index in valid:
                if index not in renumbered:
                    renumbered[index] = len(renumbered) + 1
                    aligned.append(candidates[index - 1])
            kept.append(
                _CITATION_RE.sub(lambda match: f"[{renumbered[int(match.group(1))]}]", segment.raw)
            )
            retained_claims += 1
        if not kept:
            continue
        if line.kind == "table_row" and line.table is not None and line.table not in emitted_tables:
            emitted_tables.add(line.table)
            output_lines.extend(table_heads.get(line.table, []))
        output_lines.append("".join(kept).strip())
    retained = output_lines
    if not retained:
        return None
    missing = [item.strip() for item in verification.missing_questions if item.strip()]
    gap = (
        PARTIAL_GAP_WITH_QUESTIONS + "；".join(dict.fromkeys(missing))
        if missing
        else PARTIAL_GAP_GENERIC
    )
    return PartialAnswer(
        answer="\n".join(retained) + "\n\n" + gap,
        citations=aligned,
        retained_claims=retained_claims,
    )


def is_no_context_answer(answer: str) -> bool:
    """Identify an explicit knowledge-base refusal without using scores."""

    if answer.strip() in {FALLBACK_NO_CONTEXT, FALLBACK_NOT_GROUNDED}:
        return True
    claims = split_cited_claims(answer)
    return bool(claims) and all(_EVIDENCE_GAP_RE.search(claim.text) for claim in claims)


def verify_answer(answer: str, candidates: list[Candidate]) -> VerificationResult:
    if not candidates:
        return _fallback_result(
            "unsupported",
            0.0,
            NO_CONTEXT_REASON,
            coverage="not_answered",
            verification_mode="not_run",
            answer=FALLBACK_NO_CONTEXT,
        )
    if is_no_context_answer(answer):
        return _fallback_result(
            "unsupported",
            0.0,
            ANSWER_NOT_GROUNDED_REASON,
            claims_total=len(split_cited_claims(answer)),
            coverage="not_answered",
        )
    claims = split_cited_claims(answer)
    invalid_claims = [
        claim
        for claim in claims
        if not claim.citation_indexes
        or any(index < 1 or index > len(candidates) for index in claim.citation_indexes)
    ]
    if not claims or invalid_claims:
        return _fallback_result(
            "unsupported",
            0.1,
            MISSING_OR_INVALID_CITATION_REASON,
            claims_total=len(claims),
            unsupported_claims=[claim.text for claim in invalid_claims],
        )
    citations = align_citations(answer, candidates)
    if not citations:
        return _fallback_result("unsupported", 0.1, MISSING_OR_INVALID_CITATION_REASON)
    confidence = min(0.95, 0.7 + 0.05 * len(citations))
    return VerificationResult(
        answer=answer,
        supported=True,
        status="supported",
        confidence=confidence,
        citations=citations,
        reason="valid_citation",
        coverage="complete",
        verification_mode="citation_only",
    )


def split_cited_claims(answer: str) -> list[Claim]:
    """Split with the shared line-then-sentence rules (see ``claim_split``)."""

    return [
        Claim(index=index, text=segment.text, citation_indexes=segment.citation_indexes)
        for index, segment in enumerate(split_claim_segments(answer), start=1)
    ]


def citation_issues(answer: str, candidate_count: int) -> list[dict]:
    """Describe failures using the unchanged production sentence splitter."""
    issues = []
    for claim in split_cited_claims(answer):
        invalid = [index for index in claim.citation_indexes if not 1 <= index <= candidate_count]
        if not claim.citation_indexes or invalid:
            issues.append({
                "index": claim.index, "text": claim.text,
                "citation_indexes": list(claim.citation_indexes),
                "invalid_indexes": invalid,
                "failure": "missing_citation" if not claim.citation_indexes else "citation_out_of_range",
            })
    return issues


def _build_evidence(candidates: list[Candidate], claims: list[Claim]) -> str:
    referenced = {
        index
        for claim in claims
        for index in claim.citation_indexes
        if 1 <= index <= len(candidates)
    }
    return "\n\n".join(
        (
            f"[{index}]\n标题: {candidate.heading_path or '-'}\n"
            f"内容: {candidate.content}"
        )
        for index, candidate in enumerate(candidates, start=1)
        if index in referenced
    )


def claim_limit_exceeded(answer: str, claims: list[Claim], *, steps_complete: bool) -> bool:
    if not steps_complete:
        return len(claims) > _MAX_CLAIMS
    step_claims = sum(
        len(line.segments)
        for line in split_answer_lines(answer)
        if line.kind == "text" and _NUMBERED_STEP_RE.match(line.raw)
    )
    return step_claims > _MAX_STEP_CLAIMS or len(claims) - step_claims > _MAX_CLAIMS


def _verification_messages(
    *,
    question: str,
    answer: str,
    claims: list[Claim],
    evidence: str,
    check_conditions: bool = False,
    has_presentation_preferences: bool = False,
) -> list[dict]:
    claim_payload = [
        {
            "index": claim.index,
            "text": claim.text,
            "citations": list(claim.citation_indexes),
        }
        for claim in claims
    ]
    return [
        {
            "role": "system",
            "content": (
                "你是企业知识库答案批量核验器。判断回答是否完整回应问题，并逐条判断"
                "事实断言是否被其引用编号对应的证据支持。不得用未被该断言引用的证据补强。"
                "coverage=complete 表示回答覆盖用户明确提出的每个子问题和要求的粒度；"
                "除非用户要求全部、所有、逐项或完整，不得仅因证据还有补充细节就判 partial。"
                "如果任何明确子问题只用‘未找到、未说明、无法判断、证据不足’作答，或对应"
                "断言为 partial/unsupported，则 coverage 不能是 complete，并必须把该子问题"
                "写入 missing_questions。候选片段没有提及某事，不能证明整个知识库不存在该信息。"
                "只输出 JSON：{\"coverage\":\"complete|partial|not_answered\","
                "\"missing_questions\":[\"遗漏点\"],\"claims\":[{\"index\":1,"
                "\"status\":\"supported|partial|unsupported\",\"reason\":\"简短原因\"}]}。"
                "claims 必须与输入数量和 index 完全一致。"
                + (
                    "本轮应用了展示偏好。覆盖度只判断用户明确要求的实质内容，"
                    "不要因回答语言与提问语言不同、排版不同而判为缺失；"
                    "不要从报告体裁推定用户未要求的计划、称呼或其他子问题。"
                    if has_presentation_preferences else ""
                )
                + _INFERENCE_RULE
                + (_CONDITIONS_INSTRUCTION if check_conditions else "")
            ),
        },
        {
            "role": "user",
            "content": (
                f"用户问题:\n{question or '-'}\n\n回答:\n{answer}\n\n"
                f"待核验断言:\n{json.dumps(claim_payload, ensure_ascii=False)}\n\n"
                f"候选证据:\n{evidence or '-'}"
            ),
        },
    ]


def _parse_batch(
    content: str, expected_claims: int
) -> tuple[CoverageStatus, list[SupportStatus], list[str]] | None:
    return _parse_batch_diagnostic(content, expected_claims)[0]


def _parse_batch_diagnostic(
    content: str, expected_claims: int
) -> tuple[tuple[CoverageStatus, list[SupportStatus], list[str]] | None, str | None]:
    match = _JSON_OBJECT_RE.search((content or "").strip())
    if match is None:
        return None, "json_object_missing"
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None, "invalid_json"

    coverage = str(data.get("coverage", "")).strip().lower()
    if coverage not in {"complete", "partial", "not_answered"}:
        return None, "invalid_coverage"
    rows = data.get("claims")
    if not isinstance(rows, list) or len(rows) != expected_claims:
        return None, "claim_count_mismatch"
    indexed_statuses: list[tuple[int, SupportStatus]] = []
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, dict):
            return None, "invalid_claim_row"
        try:
            index = int(row.get("index"))
        except (TypeError, ValueError):
            return None, "invalid_claim_index"
        status = str(row.get("status", "")).strip().lower()
        reason = row.get("reason")
        if index < 1 or index > expected_claims or index in seen:
            return None, "duplicate_or_out_of_range_claim_index"
        if status not in {"supported", "partial", "unsupported"}:
            return None, "invalid_claim_status"
        if not isinstance(reason, str) or not reason.strip():
            return None, "missing_claim_reason"
        seen.add(index)
        indexed_statuses.append((index, status))  # type: ignore[arg-type]
    if seen != set(range(1, expected_claims + 1)):
        return None, "incomplete_claim_indexes"
    indexed_statuses.sort(key=lambda item: item[0])
    missing = data.get("missing_questions")
    if not isinstance(missing, list):
        return None, "invalid_missing_questions"
    missing_questions = [str(value).strip() for value in missing if str(value).strip()]
    return (coverage, [status for _, status in indexed_statuses], missing_questions), None


def verifier_runtime(runtime_settings: dict[str, Any] | None) -> dict[str, Any] | None:
    """The route the verifier calls (Q-10, batch 4 E7).

    ``verifier_model`` names another model on the answer's own connection, so
    the answer is not checked by the model that wrote it. Empty keeps the
    answer model. Pricing and the thinking switch follow the named model. A
    workspace routed to a connection that does not list the model keeps its
    answer model rather than failing the turn.
    """

    model = str((runtime_settings or {}).get("verifier_model") or "").strip()
    if not model or runtime_settings is None:
        return runtime_settings
    available = runtime_settings.get("llm_available_models")
    if isinstance(available, list) and available and model not in available:
        return runtime_settings
    return {**runtime_settings, "llm_model": model}


async def _request_batch(
    messages: list[dict],
    expected_claims: int,
    *,
    cap: int,
    runtime_settings: dict[str, Any] | None,
    diagnostic: dict[str, Any],
) -> tuple[tuple[CoverageStatus, list[SupportStatus], list[str]] | None, bool]:
    """Run one verifier call; return the parsed batch and whether output was cut off."""

    diagnostic.update(caller_requested_output_cap=cap, provider_called=True)
    llm = get_llm(verifier_runtime(runtime_settings), purpose="verifier", max_output_tokens=cap)
    result = await llm.generate(messages, temperature=0)
    diagnostic["response_content"] = result.content
    diagnostic["usage"] = {"token_in": result.token_in, "token_out": result.token_out}
    raw = result.raw if isinstance(result.raw, dict) else {}
    diagnostic["verification_mode"] = "dev_rules" if raw.get("provider") == "dev" else "llm_batch"
    diagnostic["response_id"] = raw.get("id") if isinstance(raw.get("id"), str) else None
    choices = raw.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    finish_reason = choice.get("finish_reason")
    diagnostic["finish_reason"] = finish_reason
    parsed, diagnostic["parse_failure"] = _parse_batch_diagnostic(result.content, expected_claims)
    truncated = parsed is None and (
        finish_reason == "length" or (result.token_out is not None and result.token_out >= cap)
    )
    diagnostic.setdefault("attempts", []).append(
        {"cap": cap, "finish_reason": finish_reason, "token_out": result.token_out,
         "parse_failure": diagnostic["parse_failure"], "truncated": truncated}
    )
    return parsed, truncated


async def verify_answer_with_llm(
    answer: str,
    candidates: list[Candidate],
    *,
    question: str = "",
    runtime_settings: dict[str, Any] | None = None,
    answer_profile: str | None = None,
) -> VerificationResult:
    profile = resolve_answer_profile(answer_profile)
    started = time.perf_counter()
    claims = split_cited_claims(answer)
    diagnostic: dict[str, Any] = {
        "answer_profile": profile.name,
        "claims": [{"index": claim.index, "text": claim.text,
                    "citation_indexes": list(claim.citation_indexes)} for claim in claims],
        "citation_issues": citation_issues(answer, len(candidates)),
        "candidate_count": len(candidates), "provider_called": False,
        "caller_requested_output_cap": None, "response_content": None,
        "parse_failure": None, "started_monotonic": started,
    }
    try:
        result = await _verify_answer_with_llm(
            answer, candidates, question=question, runtime_settings=runtime_settings,
            answer_profile=profile.name, diagnostic=diagnostic,
        )
        if result.verification_mode == "llm_batch":
            result = replace(result, verification_mode=diagnostic.get("verification_mode", "llm_batch"))
        diagnostic.update(status=result.status, reason=result.reason, coverage=result.coverage,
                          supported=result.supported, missing_questions=result.missing_questions,
                          unsupported_claims=result.unsupported_claims)
        return result
    except BaseException as exc:
        diagnostic.update(exception_type=type(exc).__name__, status="interrupted")
        raise
    finally:
        diagnostic["duration_ms"] = (time.perf_counter() - started) * 1000
        record_verifier_diagnostic(diagnostic)


async def _verify_answer_with_llm(
    answer: str,
    candidates: list[Candidate],
    *,
    question: str,
    runtime_settings: dict[str, Any] | None,
    answer_profile: str,
    diagnostic: dict[str, Any],
) -> VerificationResult:
    base = verify_answer(answer, candidates)
    if not base.supported:
        if base.reason in {NO_CONTEXT_REASON, ANSWER_NOT_GROUNDED_REASON} and question.strip():
            return replace(base, missing_questions=[question.strip()])
        return base

    claims = split_cited_claims(answer) or [
        Claim(index=1, text=(answer or "").strip(), citation_indexes=())
    ]
    runtime = runtime_settings or {}
    if claim_limit_exceeded(answer, claims, steps_complete=bool(runtime.get("numbered_steps_complete"))):
        return _fallback_result(
            "partial",
            0.35,
            "too_many_claims",
            claims_total=len(claims),
            coverage="partial",
            verification_mode="citation_only",
            unsupported_claims=[claim.text for claim in claims],
        )

    invalid_citation_claims = [
        claim
        for claim in claims
        if not claim.citation_indexes
        or any(index < 1 or index > len(candidates) for index in claim.citation_indexes)
    ]
    if invalid_citation_claims:
        return _fallback_result(
            "unsupported",
            0.1,
            MISSING_OR_INVALID_CITATION_REASON,
            claims_total=len(claims),
            coverage="partial",
            verification_mode="citation_only",
            unsupported_claims=[claim.text for claim in invalid_citation_claims],
        )

    evidence_gap_claims = [
        claim for claim in claims if _EVIDENCE_GAP_RE.search(claim.text)
    ]
    if evidence_gap_claims:
        return _fallback_result(
            "partial",
            0.25,
            COVERAGE_INCOMPLETE_REASON,
            claims_total=len(claims),
            coverage="partial",
            verification_mode="citation_only",
            unsupported_claims=[claim.text for claim in evidence_gap_claims],
            missing_questions=[question.strip()] if question.strip() else [],
        )

    evidence = _build_evidence(candidates, claims)
    messages = _verification_messages(
        question=question,
        answer=answer,
        claims=claims,
        evidence=evidence,
        check_conditions=bool(runtime.get("verifier_checks_conditions")),
        has_presentation_preferences=bool(runtime.get("_has_presentation_preferences")),
    )
    cap = (
        resolve_answer_profile(answer_profile).small_batch_verifier_tokens
        if len(claims) <= 6
        else _LARGE_BATCH_VERIFIER_TOKENS
    )
    parsed = None
    truncated = False
    try:
        parsed, truncated = await _request_batch(
            messages, len(claims), cap=cap, runtime_settings=runtime_settings, diagnostic=diagnostic
        )
    except (ModelBudgetExceededError, ExecutionCallLimitError):
        raise
    except Exception as exc:  # noqa: BLE001 - safe refusal is the verified-first policy
        from app.evaluation.agent_scenarios import _raise_execution_abort

        _raise_execution_abort(exc)
        diagnostic["exception_type"] = type(exc).__name__
        logger.warning("LLM batch verifier failed: %s", type(exc).__name__)

    # A reasoning model can spend a small cap before the JSON starts. One
    # retry at the purpose ceiling tells "cut off" apart from "cannot verify";
    # the first call already counted, so hitting the call limit here degrades
    # instead of aborting the turn.
    retry_cap = PURPOSE_OUTPUT_TOKEN_CAPS["verifier"]
    if parsed is None and truncated and cap < retry_cap:
        try:
            parsed, truncated = await _request_batch(
                messages, len(claims), cap=retry_cap, runtime_settings=runtime_settings,
                diagnostic=diagnostic,
            )
        except ModelBudgetExceededError:
            raise
        except ExecutionCallLimitError:
            diagnostic["truncation_retry_skipped"] = "call_limit_reached"
        except Exception as exc:  # noqa: BLE001 - safe refusal is the verified-first policy
            from app.evaluation.agent_scenarios import _raise_execution_abort

            _raise_execution_abort(exc)
            diagnostic["exception_type"] = type(exc).__name__
            truncated = False
            logger.warning("LLM batch verifier retry failed: %s", type(exc).__name__)

    if parsed is None:
        return _fallback_result(
            "unsupported",
            0.1,
            VERIFIER_UNAVAILABLE_REASON,
            claims_total=len(claims),
            coverage="not_answered",
            verification_mode="llm_batch",
            degraded_reason=VERIFIER_TRUNCATED_REASON if truncated else VERIFIER_UNAVAILABLE_REASON,
            answer=VERIFIER_UNAVAILABLE_MESSAGE,
            unsupported_claims=[claim.text for claim in claims],
        )

    coverage, statuses, missing_questions = parsed
    supported_claims = sum(status == "supported" for status in statuses)
    unsupported_claims = [
        claim.text for claim, status in zip(claims, statuses) if status != "supported"
    ]
    breakdown = f"{supported_claims}/{len(statuses)}"
    if coverage == "complete" and supported_claims == len(statuses):
        return VerificationResult(
            answer=answer,
            supported=True,
            status="supported",
            confidence=max(base.confidence, 0.85),
            citations=base.citations,
            reason=f"llm_claims_supported:{breakdown}",
            claims_total=len(statuses),
            claims_supported=supported_claims,
            coverage=coverage,
            verification_mode="llm_batch",
        )

    status: SupportStatus = (
        "partial"
        if supported_claims or any(value == "partial" for value in statuses)
        else "unsupported"
    )
    reason = (
        ANSWER_NOT_GROUNDED_REASON
        if coverage == "not_answered"
        else COVERAGE_INCOMPLETE_REASON
        if coverage != "complete"
        else f"llm_claims_{status}:{breakdown}"
    )
    normalized_status: SupportStatus = "unsupported" if coverage == "not_answered" else status
    return _fallback_result(
        normalized_status,
        0.35 if normalized_status == "partial" else 0.1,
        reason,
        claims_total=len(statuses),
        claims_supported=supported_claims,
        coverage=coverage,
        verification_mode="llm_batch",
        unsupported_claims=unsupported_claims,
        missing_questions=missing_questions,
    )
