"""知识图谱抽取:从 chunk 文本用 LLM 抽实体/关系。

``extract_from_chunk`` 调 LLM 返回 ``{"entities":[...],"relations":[...]}``,``_parse_extraction``
做防御式解析(去空、去重、限量)。DevLLM 有确定性 "知识图谱抽取器" 分支供无 key 测试/CI。
任何异常或不可解析输出返回空结果,不阻断图谱构建。
"""
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from app.observability.budget import ModelBudgetExceededError
from app.providers.gateway import get_llm

logger = logging.getLogger(__name__)

# DevLLM 通过该标记识别图谱抽取调用并走确定性分支。
EXTRACTOR_MARKER = "知识图谱抽取器"
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)
# 单 chunk 抽取上限,防止单段产出爆炸。
_MAX_ENTITIES = 12
_MAX_RELATIONS = 12


@dataclass
class ExtractedEntity:
    name: str
    type: str = ""
    description: str = ""


@dataclass
class ExtractedRelation:
    source: str
    target: str
    type: str = ""


@dataclass
class ExtractionResult:
    entities: list[ExtractedEntity] = field(default_factory=list)
    relations: list[ExtractedRelation] = field(default_factory=list)


def _extractor_messages(content: str) -> list[dict]:
    return [
        {
            "role": "system",
            "content": (
                f"你是企业知识库{EXTRACTOR_MARKER}。从给定文本抽取关键实体与实体间关系。"
                "只输出 JSON,格式为 {\"entities\":[{\"name\":\"\",\"type\":\"\"}],"
                "\"relations\":[{\"source\":\"\",\"target\":\"\",\"type\":\"\"}]}。"
                "实体名用文本中的原词,relations 的 source/target 必须是 entities 中的名字。"
            ),
        },
        {"role": "user", "content": f"文本:\n{content}"},
    ]


def _clean(value: object) -> str:
    return str(value or "").strip()


def _parse_extraction(content: str) -> ExtractionResult:
    match = _JSON_OBJECT_RE.search(content or "")
    if match is None:
        return ExtractionResult()
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return ExtractionResult()

    entities: list[ExtractedEntity] = []
    seen_names: set[str] = set()
    for item in data.get("entities", []) or []:
        if not isinstance(item, dict):
            continue
        name = _clean(item.get("name"))
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        entities.append(
            ExtractedEntity(name=name, type=_clean(item.get("type")), description=_clean(item.get("description")))
        )
        if len(entities) >= _MAX_ENTITIES:
            break

    relations: list[ExtractedRelation] = []
    for item in data.get("relations", []) or []:
        if not isinstance(item, dict):
            continue
        source = _clean(item.get("source"))
        target = _clean(item.get("target"))
        if not source or not target or source == target:
            continue
        relations.append(ExtractedRelation(source=source, target=target, type=_clean(item.get("type"))))
        if len(relations) >= _MAX_RELATIONS:
            break

    return ExtractionResult(entities=entities, relations=relations)


async def extract_from_chunk(
    content: str, runtime_settings: dict[str, Any] | None = None
) -> ExtractionResult:
    if not (content or "").strip():
        return ExtractionResult()
    try:
        result = await get_llm(
            runtime_settings, purpose="graph_extraction", max_output_tokens=1024
        ).generate(_extractor_messages(content))
    except ModelBudgetExceededError:
        # 图谱构建依赖模型抽取；预算耗尽必须由 worker 记录为明确失败，不能伪装成空图谱成功。
        raise
    except Exception as exc:  # noqa: BLE001 - 非预算类抽取失败不应中断整轮构建
        logger.warning("graph extraction failed: %s", exc)
        return ExtractionResult()
    return _parse_extraction(result.content)
