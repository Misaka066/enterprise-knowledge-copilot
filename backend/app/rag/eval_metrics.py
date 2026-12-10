"""RAGAS 式生成侧评测指标:faithfulness / answer_relevancy / context_precision。

判定统一通过 LLM "评测打分器" 完成(DevLLM 有确定性 overlap 分支供 CI);claim
拆分用轻量句子切分(确定性)。联合正确性/语义拒答协议失败保留未知值；strict 模式失败。
"""
import asyncio
import json
import logging
import math
import re
from typing import Any

from app.config import settings
from app.observability.budget import ModelBudgetExceededError
from app.providers.gateway import get_llm
from app.providers.resilience import RetryPolicy, retry_async
from app.rag.claim_split import split_claim_segments, split_claim_texts

logger = logging.getLogger(__name__)

# DevLLM 通过该标记识别打分调用并走确定性 overlap 分支。
SCORER_MARKER = "评测打分器"
# v2 (2026-09-25): answer correctness judges only what the question asks; the
# v1 judge scored a complete answer 0 for leaving out reference detail the
# question never asked for (mf-ho-h03-1).
# v3 (2026-09-25): a question may carry scoring rules apart from its reference
# answer, and the judge decides on them; refusal questions get their own rule,
# since v2 scored a correct refusal 0 (mf-ho-h06-7).
# v4: one independent call returns correctness and question-relative refusal.
EVAL_JUDGE_PROMPT_VERSION = "eval-judge-v4"
# Additive diagnostics retain the strict legacy scalar and historical artifacts.
METRIC_CONTRACT_VERSION = "rag-metric-contract/v3"
EVIDENCE_JUDGE_PROMPT_VERSION = "evidence-support/v2"
EVIDENCE_SUPPORT_TASKS = frozenset({"断言是否被证据支持", "该引用片段是否直接支持该断言"})
EVIDENCE_SUPPORT_RULE = (
    "按给定证据是否在语义上支持断言判断，不要求逐字相同。允许不改变含义的同义表达；"
    "省略的主语或指代只有能由给定问题和证据唯一确定时才可补全。"
    "问题仅用于确定所问对象或消解指代，不能作为事实证据；断言中的事实仍须全部得到本次证据支持。"
    "必须保留实体、时间、条件、数量和肯定/否定的含义；主体不明确、证据不足、与证据相反、"
    "或需引入外部知识和猜测才能成立时判 false，不能把仅仅相关视为支持。"
)
# Only exact generic notices are non-factual. A business denial, a source-specific
# statement, or a refusal that also asserts a fact must still be judged.
NONFACTUAL_REFUSAL_NOTICES = frozenset({
    "本轮未检索到可用资料，暂时无法回答", "请核对知识库范围或换一种问法",
    "本轮已检索到候选资料，但尚未确认能支持回答的依据，暂时无法回答",
    "请核对相关文档或补充问题条件",
    "无法回答", "资料不足，无法回答", "无法基于知识库回答",
    "未在知识库中找到与问题相关的内容，无法基于知识库回答",
    "当前知识库中没有足够的信息回答该问题",
    "抱歉，无法基于现有资料回答该问题",
})
ANSWER_CORRECTNESS_TASK = (
    "候选回答是否正确回答了问题明确提出的每一项，且与标准答案中对应的内容一致、"
    "没有与知识库证据冲突。标准答案中超出问题所问范围的补充信息，候选回答未提及不算错误；"
    "问题明确要求的内容缺失或与标准答案不一致，判为 false"
)
RUBRIC_CORRECTNESS_TASK = (
    "依据评分规则判定候选回答是否正确。候选回答须覆盖每一条必答要点，措辞可以不同，"
    "但数值、名称、编号、地址必须一致；出现任何一条禁止情形即判 false；与知识库证据冲突判 false。"
    "可提及要点，以及参考答案中评分规则以外的内容，都不作要求。参考答案只用于理解要点的含义"
)
REFUSAL_RULE = (
    "本题正确性要求拒答：候选回答明确表示资料或知识库中缺乏可以提供的所问信息、无法据此回答，"
    "且没有给出或编造问题所问的具体内容，即满足拒答要求。"
    "系统统一的拒答句（如“未在知识库中找到与问题相关的内容，无法基于知识库回答。”）"
    "也满足评分规则中缺乏可提供信息的要求，不必复述问题对象。"
    "如果本题评分规则允许依据资料说明不对外提供，该说明同样满足要求。禁止情形仍必须遵守"
)
SEMANTIC_REFUSAL_TASK = (
    "独立判断 semantic_refusal：只依据问题实际索要的内容与候选回答，不能从题型、参考答案、"
    "评分规则或 correctness 推导。回答拒绝或表示无法提供所问的实质内容且未给出该内容时为 true。"
    "问私人号码而答不对外提供属于拒答；问号码能否公开而答不对外提供属于正常回答(false)。"
    "正常业务否定结论（如条件不满足所以不能申请）不是拒答。给出所问号码同时声称无法提供"
    "不是拒答。可答问题被拒绝也须标 true。"
)
JOINT_OUTPUT_PROTOCOL = (
    '只输出 JSON：{"correctness": true|false|null, "semantic_refusal": true|false}。'
    "有参考答案时 correctness 必须为布尔值；没有参考答案时 correctness 必须为 null。"
    "semantic_refusal 在所有题上必须为布尔值。"
)
# Every text the correctness judge can be given; the prompt manifest hashes them.
JUDGE_TASK_TEXTS = (ANSWER_CORRECTNESS_TASK, RUBRIC_CORRECTNESS_TASK, REFUSAL_RULE,
                    SEMANTIC_REFUSAL_TASK, JOINT_OUTPUT_PROTOCOL)
_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
# 测试通过替换该属性避免真实等待。
_judge_sleep = asyncio.sleep


def _judge_retry_policy() -> RetryPolicy:
    """Longer, judge-only backoff on top of the generic provider retry.

    The strict gate scores every case with many sequential judge calls, so a
    gateway blip lasting longer than the user-facing retry window would fail the
    entire run. Only network-class failures are retried here; invalid judge JSON
    and budget exhaustion still fail immediately.
    """
    return RetryPolicy(
        attempts=max(1, int(settings.eval_judge_retry_attempts)),
        base_seconds=max(0.0, float(settings.eval_judge_retry_base_seconds)),
        max_seconds=max(0.0, float(settings.eval_judge_retry_max_seconds)),
    )


def split_claims(answer: str) -> list[str]:
    """Answer claims without citation markers, split exactly like the verifier."""
    return split_claim_texts(answer)


def citation_coverage(answer: str, candidate_count: int) -> float | None:
    """Share of answer claims carrying at least one valid citation index."""

    claims = split_claim_segments(answer)
    covered = sum(
        any(1 <= index <= candidate_count for index in claim.citation_values)
        for claim in claims
    )
    return covered / len(claims) if claims else None


def _scorer_messages(task: str, target: str, evidence_label: str, evidence: str) -> list[dict]:
    rule = EVIDENCE_SUPPORT_RULE if task in EVIDENCE_SUPPORT_TASKS else ""
    return [
        {
            "role": "system",
            "content": (
                f"你是企业知识库{SCORER_MARKER}。只输出 JSON,格式为 "
                '{"verdict": true|false}。判定任务:' + task + ("。" + rule if rule else "")
            ),
        },
        {
            "role": "user",
            "content": f"待判定:{target}\n{evidence_label}:{evidence}",
        },
    ]


async def _judge(
    task: str,
    target: str,
    evidence_label: str,
    evidence: str,
    runtime_settings: dict[str, Any] | None,
    *,
    strict: bool = False,
) -> bool | None:
    try:
        messages = _scorer_messages(task, target, evidence_label, evidence)

        async def call():
            return await get_llm(
                runtime_settings, purpose="eval_metric", max_output_tokens=512
            ).generate(messages, temperature=0)

        if strict and not (runtime_settings or {}).get("provider_resilience_enabled"):
            result = await retry_async(
                call, policy=_judge_retry_policy(), sleep=_judge_sleep
            )
        else:
            # 交互式评估不值得为一次打分等到几十秒;沿用 Provider 默认重试。
            result = await call()
    except ModelBudgetExceededError:
        # 生成评测必须明确报告预算耗尽，不能把未执行的裁判调用伪装成负样本。
        raise
    except Exception as exc:  # noqa: BLE001 - 非预算类打分失败不应阻断整轮评测
        if strict:
            raise RuntimeError("eval_judge_unavailable") from exc
        logger.warning("eval scorer failed: %s", exc)
        return None
    match = _JSON_RE.search(result.content or "")
    if match is None:
        if strict:
            raise RuntimeError("eval_judge_invalid_response")
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        if strict:
            raise RuntimeError("eval_judge_invalid_response") from None
        return None
    if not isinstance(data, dict) or not isinstance(data.get("verdict"), bool):
        if strict:
            raise RuntimeError("eval_judge_invalid_response")
        return None
    return bool(data.get("verdict"))


def factual_claims(answer: str) -> list[str]:
    """Conservative exact-notice exclusion, independent of expected/refusal labels."""
    return [claim for claim in split_claims(answer)
            if claim.strip() not in NONFACTUAL_REFUSAL_NOTICES]


def metric_observations(
    details: list[dict[str, Any]], *, planned_cases: int | None = None,
) -> dict[str, Any]:
    """One report contract for persisted runs, partial runs and exported reports.

    Means use known scores; coverage keeps every planned case in its denominator.
    A missing generation is separate from an unscored Judge and from a bad answer.
    """
    total = max(len(details), planned_cases if planned_cases is not None else len(details))

    def numeric(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

    def observed(rows: list[dict], key: str, denominator: int) -> dict[str, Any]:
        values = [float(row[key]) for row in rows if numeric(row.get(key))]
        return {
            "value": sum(values) / len(values) if values else None,
            "scored": len(values), "unscored": denominator - len(values),
            "coverage": len(values) / denominator if denominator else None,
        }

    generated = [row for row in details if "generated_answer" in row]
    groups = {}
    for label, expected in (("answerable", False), ("expected_refusal", True)):
        rows = [row for row in details if row.get("expected_refusal") is expected]
        raw = observed(rows, "faithfulness", len(rows))
        factual = observed(rows, "faithfulness_factual", len(rows))
        groups[label] = {
            "cases": len(rows), "legacy_faithfulness": raw["value"],
            "legacy_scored": raw["scored"], "factual_faithfulness": factual["value"],
            "factual_scored": factual["scored"],
            "no_factual_claims": sum(
                (row.get("faithfulness_diagnostics") or {}).get("factual_claims") == 0
                for row in rows
            ),
        }
    outcomes = {key: 0 for key in (
        "correct_answer", "incorrect_answer", "correct_refusal", "incorrect_refusal", "false_refusal",
        "missed_refusal", "semantic_refusal_unknown", "correctness_unknown",
    )}
    for row in generated:
        predicted = row.get("predicted_refusal")
        expected = row.get("expected_refusal")
        correct = row.get("answer_correctness")
        if not isinstance(predicted, bool):
            outcomes["semantic_refusal_unknown"] += 1
        elif expected is True:
            # Refusal style and correctness are independent: a refused answer
            # can still introduce a forbidden unsupported assertion.
            if predicted and correct == 1.0:
                outcomes["correct_refusal"] += 1
            elif predicted and correct is not None:
                outcomes["incorrect_refusal"] += 1
            elif predicted:
                outcomes["correctness_unknown"] += 1
            elif not predicted:
                outcomes["missed_refusal"] += 1
        elif expected is False:
            if predicted:
                outcomes["false_refusal"] += 1
            elif correct is not None:
                outcomes["correct_answer" if correct == 1.0 else "incorrect_answer"] += 1
            else:
                outcomes["correctness_unknown"] += 1
    return {
        "contract_version": METRIC_CONTRACT_VERSION,
        "planned_cases": total, "observed_cases": len(details),
        "generation_completed": len(generated),
        "generation_completion_rate": len(generated) / total if total else None,
        "metrics": {
            name: observed(details, name, total) for name in (
                "answer_correctness", "faithfulness", "faithfulness_factual",
                "answer_relevancy", "context_precision", "citation_accuracy",
            )
        },
        "faithfulness_groups": groups,
        "outcomes": outcomes,
        "context_precision_modes": {
            mode: sum(row.get("context_precision_mode") == mode for row in details)
            for mode in ("gold_chunk_match", "semantic_relevance")
        },
        "latency_contract": {
            "case_latency_ms": "generation_and_offline_scoring",
            "response_completion_latency_ms": "complete_delivered_answer",
            "scoring_latency_ms": "offline_judge_wall_clock",
            "first_token_latency_ms": "may_be_provisional",
        },
    }


async def faithfulness(
    answer: str,
    context: str,
    runtime_settings: dict[str, Any] | None = None,
    *,
    strict: bool = False,
    diagnostics: dict[str, Any] | None = None,
    question: str | None = None,
) -> float | None:
    """Legacy all-claim score; additive factual diagnostics reuse these same calls.

    Unknown verdicts never become negative labels. ``factual_score`` excludes
    only exact generic refusal notices; a pure notice has no applicable facts.
    """
    claims = split_claims(answer)
    factual = set(factual_claims(answer))
    verdicts: list[bool | None] = []
    fact_verdicts: list[bool | None] = []
    for claim in claims:
        # A sentence splitter can leave an omitted subject. The question keeps
        # that referent available but is explicitly not additional evidence.
        target = (f"问题（仅用于消解指代，不作事实证据）:{question}\n断言:{claim}"
                  if question else claim)
        verdict = await _judge(
            "断言是否被证据支持", target, "证据", context, runtime_settings, strict=strict,
        )
        verdicts.append(verdict)
        if claim in factual:
            fact_verdicts.append(verdict)
    raw = (sum(verdicts) / len(verdicts)
           if verdicts and all(isinstance(item, bool) for item in verdicts) else None)
    fact_score = (sum(fact_verdicts) / len(fact_verdicts)
                  if fact_verdicts and all(isinstance(item, bool) for item in fact_verdicts) else None)
    if diagnostics is not None:
        diagnostics.update(
            contract_version=METRIC_CONTRACT_VERSION,
            evidence_prompt_version=EVIDENCE_JUDGE_PROMPT_VERSION,
            total_claims=len(claims), factual_claims=len(fact_verdicts),
            refusal_notice_claims=len(claims) - len(fact_verdicts),
            unknown_claims=sum(item is None for item in verdicts),
            factual_score=fact_score,
            factual_unscored_reason=("no_factual_claims" if not fact_verdicts
                                     else "judge_unknown" if fact_score is None else None),
        )
    return raw


async def answer_relevancy(
    question: str,
    answer: str,
    runtime_settings: dict[str, Any] | None = None,
    *,
    strict: bool = False,
) -> float | None:
    """答案是否切题回应问题(0/1); Judge 故障保持 None。"""
    if not (answer or "").strip():
        return 0.0
    relevant = await _judge(
        "回答是否切题地回应了问题", answer, "问题", question, runtime_settings, strict=strict
    )
    return float(relevant) if relevant is not None else None


async def context_precision(
    question: str,
    candidates: list,
    expected_ids: set[str] | None,
    runtime_settings: dict[str, Any] | None = None,
    *,
    strict: bool = False,
) -> float | None:
    """Gold chunk match share if annotated; otherwise semantic relevance share.

    Gold coverage is not guaranteed complete: a non-gold chunk is not proved
    irrelevant. No candidates or an unknown Judge verdict returns None.
    """
    if not candidates:
        return None
    if expected_ids:
        relevant = sum(1 for cand in candidates if str(cand.chunk_id) in expected_ids)
        return relevant / len(candidates)
    relevant = 0
    for cand in candidates:
        verdict = await _judge(
            "片段是否与问题相关", cand.content, "问题", question, runtime_settings, strict=strict
        )
        if verdict is None:
            return None
        relevant += int(verdict)
    return relevant / len(candidates)


async def citation_accuracy(
    question: str,
    cited: list,
    expected_ids: set[str] | None,
    runtime_settings: dict[str, Any] | None = None,
    *,
    strict: bool = False,
) -> float | None:
    """答案实际引用的片段中"可信(相关/标注)"的比例。未引用任何片段返回 None。"""
    if not cited:
        return None
    if expected_ids:
        accurate = sum(1 for cand in cited if str(cand.chunk_id) in expected_ids)
        return accurate / len(cited)
    accurate = 0
    for cand in cited:
        verdict = await _judge(
            "片段是否与问题相关", cand.content, "问题", question, runtime_settings, strict=strict
        )
        if verdict is None:
            return None
        accurate += int(verdict)
    return accurate / len(cited)


async def citation_support_accuracy(
    answer: str,
    candidates: list,
    runtime_settings: dict[str, Any] | None = None,
    *,
    strict: bool = False,
) -> float | None:
    """Judge every ``claim -> [citation]`` relation in a generated answer.

    The public citation convention is one-based and maps directly to the ordered
    retrieval context. A sentence may cite more than one chunk; each edge is
    scored independently so a generally correct answer cannot hide an unrelated
    citation behind another valid source.
    """
    checks: list[tuple[str, str]] = []
    for claim in split_claim_segments(answer):
        for value in claim.citation_values:
            index = value - 1
            if 0 <= index < len(candidates):
                checks.append((claim.text, str(candidates[index].content)))
    if not checks:
        return None
    supported = 0
    for claim, evidence in checks:
        verdict = await _judge(
            "该引用片段是否直接支持该断言",
            claim,
            "引用片段",
            evidence,
            runtime_settings,
            strict=strict,
        )
        if verdict is None:
            return None
        supported += int(verdict)
    return supported / len(checks)


async def answer_assessment(
    question: str,
    answer: str,
    expected_answer: str | None,
    context: str,
    runtime_settings: dict[str, Any] | None = None,
    *,
    strict: bool = False,
    scoring_rubric: dict[str, list[str]] | None = None,
    refusal: bool = False,
) -> dict[str, bool | None]:
    """Independent binary judge for agreement with a labeled business answer.

    With a scoring rubric the verdict follows its rules and the reference answer
    only illustrates them; without one the reference answer is the standard.
    """
    has_reference = bool((expected_answer or "").strip())
    target = f"问题:{question}\n候选回答:{answer}\n"
    if not has_reference:
        task = ANSWER_CORRECTNESS_TASK
        target += "没有参考答案；correctness 必须为 null，仅判 semantic_refusal。"
    elif scoring_rubric:
        task = RUBRIC_CORRECTNESS_TASK
        target += f"参考答案:{expected_answer}\n评分规则:\n{_format_rubric(scoring_rubric)}"
    else:
        task = ANSWER_CORRECTNESS_TASK
        target += f"标准答案:{expected_answer}"
    if refusal:
        task = f"{task}。{REFUSAL_RULE}"
    messages = [
        {"role": "system", "content": f"你是企业知识库{SCORER_MARKER}。"
         f"{JOINT_OUTPUT_PROTOCOL}\ncorrectness 判定任务：{task}\n{SEMANTIC_REFUSAL_TASK}"},
        {"role": "user", "content": f"待判定:{target}\n证据:知识库证据:{context}"},
    ]
    async def call():
        return await get_llm(runtime_settings, purpose="eval_metric", max_output_tokens=512).generate(
            messages, temperature=0,
        )
    unknown = {"correctness": None, "semantic_refusal": None}
    try:
        result = (await retry_async(call, policy=_judge_retry_policy(), sleep=_judge_sleep)
                  if strict and not (runtime_settings or {}).get("provider_resilience_enabled") else await call())
    except ModelBudgetExceededError:
        raise
    except Exception as exc:
        if strict:
            raise RuntimeError("eval_judge_unavailable") from exc
        logger.warning("joint eval scorer unavailable: %s", type(exc).__name__)
        return unknown
    try:
        match = _JSON_RE.search(result.content or "")
        data = json.loads(match.group(0)) if match else None
        if not isinstance(data, dict) or not isinstance(data.get("semantic_refusal"), bool):
            raise ValueError("semantic_refusal_missing")
        if "correctness" not in data or (
            not isinstance(data["correctness"], bool) if has_reference else data["correctness"] is not None
        ):
            raise ValueError("correctness_invalid")
        return {key: data[key] for key in unknown}
    except (ValueError, TypeError):
        if strict:
            raise RuntimeError("eval_judge_invalid_response") from None
        return unknown


async def answer_correctness(
    question: str, answer: str, expected_answer: str | None, context: str,
    runtime_settings: dict[str, Any] | None = None, *, strict: bool = False,
    scoring_rubric: dict[str, list[str]] | None = None, refusal: bool = False,
) -> float | None:
    """Scalar compatibility entry point; unlabelled answers require no call."""
    if not (expected_answer or "").strip():
        return None
    result = await answer_assessment(question, answer, expected_answer, context, runtime_settings,
                                     strict=strict, scoring_rubric=scoring_rubric, refusal=refusal)
    return float(result["correctness"]) if result["correctness"] is not None else None


def _format_rubric(rubric: dict[str, list[str]]) -> str:
    sections = (("必答要点", "required"), ("可提及要点（不作要求）", "optional"), ("禁止情形", "forbidden"))
    lines = []
    for label, kind in sections:
        points = rubric.get(kind) or []
        lines.append(f"{label}:" + ("；".join(points) if points else "无"))
    return "\n".join(lines)
