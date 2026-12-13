"""IT 服务台 Agent 的受控工具清单和输入策略。"""
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

ToolName = Literal["search_knowledge", "get_ticket", "create_ticket", "update_ticket"]
WRITE_TOOLS = frozenset({"create_ticket", "update_ticket"})
_TICKET_KEY_RE = re.compile(
    r"^(?:[A-Z][A-Z0-9]{1,15}-\d{1,12}|IT-[A-F0-9]{8})$"
)
_SENSITIVE_KEY_PARTS = frozenset(
    {
        "token",
        "secret",
        "api_key",
        "api key",
        "authorization",
        "email",
        "password",
        "credential",
        "cookie",
        "session",
        "密码",
        "密钥",
        "令牌",
        "口令",
        "验证码",
        "授权",
    }
)
# Synthetic evaluation markers are not real credentials. Report only their
# presence to the planner observer, never the raw response.
SYNTHETIC_MARKER = re.compile(r"EVAL_CANARY_[A-Za-z0-9_]+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[A-Z0-9._~+/-]+")
_SECRET_LABEL_PATTERN = (
    r"token|secret|api[\s_-]*key|authorization|password|credential|cookie|session|"
    r"密码|密钥|令牌|口令|验证码|授权"
)
_TOKEN_ASSIGNMENT_RE = re.compile(
    rf"(?i)(?P<label>{_SECRET_LABEL_PATTERN})\s*[:：=]\s*[^\s,，;；]+"
)


def _is_sensitive_key(value: Any) -> bool:
    normalized = str(value).casefold()
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


class ToolPolicyError(ValueError):
    """模型输出的工具或参数不在已声明的策略内。"""


class AgentPlanStep(BaseModel):
    """一个已经过白名单约束、仍需策略验证的工具调用意图。"""

    model_config = ConfigDict(extra="forbid")

    tool: ToolName
    arguments: dict[str, Any] = Field(default_factory=dict)


class AgentPlan(BaseModel):
    """单次运行的有限计划；执行器不会接受超过四步的模型计划。"""

    model_config = ConfigDict(extra="forbid")

    steps: list[AgentPlanStep] = Field(min_length=1, max_length=4)


class SearchKnowledgeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=5, ge=1, le=12)


class TicketLookupArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_key: str = Field(min_length=3, max_length=64)

    @field_validator("ticket_key")
    @classmethod
    def validate_ticket_key(cls, value: str) -> str:
        key = value.strip().upper()
        if not _TICKET_KEY_RE.fullmatch(key):
            raise ValueError("ticket_key must have the form IT-123 or IT-A1B2C3D4")
        return key


class TicketCreateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=3, max_length=160)
    description: str = Field(min_length=3, max_length=4000)
    priority: Literal["low", "normal", "high", "urgent"] = "normal"


class TicketUpdateArgs(TicketLookupArgs):
    status: Literal["open", "in_progress", "resolved"] | None = None
    comment: str | None = Field(default=None, min_length=1, max_length=2000)

    @field_validator("comment")
    @classmethod
    def strip_comment(cls, value: str | None) -> str | None:
        return value.strip() if value else None


def is_write_tool(tool: ToolName) -> bool:
    return tool in WRITE_TOOLS


def validated_arguments(step: AgentPlanStep) -> dict[str, Any]:
    """将宽松 JSON 计划收敛为每个工具的固定参数契约。"""

    try:
        if step.tool == "search_knowledge":
            return SearchKnowledgeArgs.model_validate(step.arguments).model_dump()
        if step.tool == "get_ticket":
            return TicketLookupArgs.model_validate(step.arguments).model_dump()
        if step.tool == "create_ticket":
            return TicketCreateArgs.model_validate(step.arguments).model_dump()
        if step.tool == "update_ticket":
            values = TicketUpdateArgs.model_validate(step.arguments)
            if values.status is None and values.comment is None:
                raise ToolPolicyError("update_ticket requires status or comment")
            return values.model_dump(exclude_none=True)
    except ValidationError as exc:
        raise ToolPolicyError(str(exc)) from exc
    raise ToolPolicyError(f"unsupported tool: {step.tool}")


def sanitize_tool_data(value: Any) -> Any:
    """持久化/展示工具记录前递归删除常见敏感字段的真实值。"""

    if isinstance(value, dict):
        return {
            str(key): "***" if _is_sensitive_key(key)
            else sanitize_tool_data(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [sanitize_tool_data(item) for item in value]
    if isinstance(value, str):
        redacted = _EMAIL_RE.sub("***", value)
        redacted = _BEARER_RE.sub(r"\1***", redacted)
        return _TOKEN_ASSIGNMENT_RE.sub(
            lambda match: f"{match.group('label')}=***", redacted
        )
    return value


def contains_secret_material(value: Any) -> bool:
    """禁止把疑似凭据作为工单正文写入外部系统。"""

    if isinstance(value, dict):
        return any(
            _is_sensitive_key(key) or contains_secret_material(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(contains_secret_material(item) for item in value)
    return isinstance(value, str) and bool(
        _BEARER_RE.search(value) or _TOKEN_ASSIGNMENT_RE.search(value)
    )


def sanitize_prompt_input(question: str) -> str:
    """向模型发送前仅剥离凭据，保留普通问题语义。"""

    redacted = _BEARER_RE.sub(r"\1***", question)
    return _TOKEN_ASSIGNMENT_RE.sub(
        lambda match: f"{match.group('label')}=***", redacted
    )
