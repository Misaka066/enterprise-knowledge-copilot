"""历史感知查询改写。

把带指代/省略的追问(如"它的期限呢?")结合多轮历史改写成独立、自包含、可直接
用于检索的查询。仅在 `enable_query_rewrite` 开启且存在历史时才调用 LLM;否则原样
返回。任何异常或空结果都回退原问题,保证不致命(让该开关"真生效"而非空转)。
"""
import logging
from typing import Any

from app.config import settings
from app.observability.budget import ModelBudgetExceededError
from app.providers.gateway import get_llm
from app.rag.prompt import truncate_history
from app.retrieval.segmentation import extract_exact_identifiers

logger = logging.getLogger(__name__)

# DevLLM 通过该标记识别"查询改写器"调用并确定性返回末轮问题(供 CI)。
REWRITE_MARKER = "检索查询改写器"
LATEST_QUESTION_MARKER = "最新问题:"

_SYSTEM_PROMPT = (
    f"你是{REWRITE_MARKER}。请根据对话历史,把用户的最新问题中的指代(它/这/那/上述等)"
    "与省略补全,改写成一个独立、自包含、可直接用于知识库检索的查询。"
    "必须原样保留原问题中的所有报错码、表单编号、系统代号、版本号与英文标识符,不得意译或省略。"
    "只输出改写后的查询本身,不要解释、不要加引号、不要换行。"
)


def _preserve_identifiers(original: str, rewritten: str) -> str:
    """确定性保底：若改写模型误删了原问题里的精确标识符，则补回末尾避免词法锚点丢失。"""
    if not rewritten:
        return original
    lowered = rewritten.lower()
    missing = [
        ident
        for ident in extract_exact_identifiers(original)
        if ident.lower() not in lowered
    ]
    if not missing:
        return rewritten
    return f"{rewritten} {' '.join(missing)}"


def _build_messages(question: str, history: list[dict]) -> list[dict]:
    lines = ["对话历史:"]
    for message in history:
        role = "用户" if message.get("role") == "user" else "助手"
        content = str(message.get("content", "")).strip()
        if content:
            lines.append(f"{role}: {content}")
    lines.append("")
    lines.append(f"{LATEST_QUESTION_MARKER}{question}")
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


async def rewrite_query(
    question: str,
    history: list[dict] | None,
    runtime_settings: dict[str, Any] | None = None,
) -> str:
    """返回用于检索的查询。无历史/未开启/出错时回退原问题。"""
    enabled = bool(
        (runtime_settings or {}).get("enable_query_rewrite", settings.enable_query_rewrite)
    )
    cleaned = (question or "").strip()
    if not enabled or not history or not cleaned:
        return cleaned

    try:
        result = await get_llm(
            runtime_settings, purpose="query_rewrite", max_output_tokens=512
        ).generate(_build_messages(cleaned, truncate_history(history, max_tokens=800)))
    except ModelBudgetExceededError:
        raise
    except Exception as exc:  # noqa: BLE001 - 改写失败不应阻断问答
        logger.warning("query rewrite failed, fall back to original question: %s", exc)
        return cleaned

    rewritten = (result.content or "").strip()
    # 模型可能多输出前后缀,取首个非空行;为空则回退原问题。
    first_line = next((line.strip() for line in rewritten.splitlines() if line.strip()), "")
    return _preserve_identifiers(cleaned, first_line) if first_line else cleaned
