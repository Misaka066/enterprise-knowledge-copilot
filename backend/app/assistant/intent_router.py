"""Model-backed routing for the unified assistant entry point.

The router has an intentionally narrow trust boundary: only the current user
input and a static, finite tool catalog are sent to the model. Conversation
history, retrieval output and Memory are never part of routing, with one
bounded exception (U-01): :class:`ConversationState` carries validated ticket
keys the user already named or a task already touched. That state may supply
the *object* of a follow-up ("那帮我查一下进度"), never its action or any
write authority: writes still need explicit wording in the current input and
human approval.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.observability.budget import UserBudgetExceededError, UserBudgetOverdraftExceededError
from app.providers.gateway import get_llm


logger = logging.getLogger(__name__)

AssistantRoute = Literal["answer", "task", "clarify", "cancelled"]
AssistantHandling = Literal["auto", "answer", "task"]
TaskKind = Literal["none", "ticket_lookup", "ticket_write"]
AmbiguityKind = Literal[
    "none", "action_or_advice", "missing_target", "missing_action", "unsupported"
]

_TICKET_KEY = r"(?:[A-Z][A-Z0-9]{1,15}-\d{1,12}|IT-[A-F0-9]{8})"
_WRITE_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"(?:创建|新建|提交|登记|开立|发起|报障|报修).{0,24}(?:工单|ticket)",
        r"(?:工单|ticket).{0,24}(?:创建|新建|提交|登记|更新|修改|关闭|解决|标记|指派|分配)",
        rf"(?:更新|修改|关闭|解决|标记|指派|分配).{{0,24}}(?:{_TICKET_KEY})",
        r"(?:我要|帮我|请|麻烦).{0,12}(?:报障|报修)",
        r"\b(?:create|open|file|submit|update|modify|close|resolve|assign)\b.{0,40}\b(?:ticket|incident)\b",
    )
)
_READ_TASK_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        rf"(?:查询|查看|查一下|进度|状态).{{0,24}}(?:工单|ticket|{_TICKET_KEY})",
        r"(?:工单|ticket).{0,24}(?:查询|查看|进度|状态)",
        rf"\b{_TICKET_KEY}\b",
        r"\b(?:get|find|show|check)\b.{0,40}\b(?:ticket|incident)\b",
    )
)
_AMBIGUOUS_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"(?:帮我|请|麻烦).{0,10}(?:处理|解决|搞定).{0,30}(?:问题|故障|一下)?$",
        r"\b(?:help me|please)\s+(?:handle|fix|deal with|resolve)\b.{0,50}$",
    )
)
_NEGATED_WRITE_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"(?:不要|无需|别(?!人|忘)|不必).{0,24}(?:创建|新建|提交|登记|报障|报修|工单|ticket)",
        # Declining an update ("先别关闭它") is not a request to make one.
        r"(?:不要|无需|不必|不用|先别|别(?!人|忘))(?:再)?(?:帮我)?(?:把|将)?.{0,4}(?:更新|修改|关闭|标记|解决|指派|分配)",
        r"(?:don't|do not|without)\b.{0,36}\b(?:create|open|file|submit|ticket|incident)\b",
    )
)

# Follow-ups that point back at a ticket without naming it. The reference must
# sit right next to the verb ("把它关闭", "关闭这个工单"): bare 这个/那个/该 would
# also match "这个配置怎么修改" or "应该如何关闭防火墙".
_TICKET_REF = r"(?:它|这个工单|那个工单|该工单|这张(?:工)?单|那张(?:工)?单|这单|那单|刚才的工单|上面的工单)"
_LEAD = r"^(?:那|那就|那么|好的?|请|麻烦|帮我|你|再)*"
_FOLLOWUP_READ_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        rf"{_TICKET_REF}(?:的|现在的?)?(?:处理)?(?:进度|状态)",
        r"^(?:那)?(?:现在)?(?:进度|状态)(?:呢|如何)?[？?]?$",
        rf"^(?:那)?{_TICKET_REF}?(?:现在)?处理到哪(?:一步|了)?[？?]?$",
        rf"{_LEAD}查(?:一下|询|看|看一下)?(?:{_TICKET_REF}的?|现在的?)?(?:进度|状态)",
        r"\b(?:its|that ticket'?s?)\s+(?:status|progress)\b",
    )
)
_FOLLOWUP_WRITE_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        rf"{_LEAD}(?:把|将)?{_TICKET_REF}(?:给我)?(?:更新|修改|关闭|标记(?:为|成)已解决|解决掉|指派|分配)",
        rf"{_LEAD}(?:更新|修改|关闭|指派|分配)(?:一下)?{_TICKET_REF}",
        rf"{_LEAD}(?:更新|修改|关闭|解决|指派|分配)(?:一下)?(?:我的)?工单",
        r"^(?:please\s+)?(?:close|resolve|update|assign)\s+(?:it|that ticket|this ticket)\b",
    )
)
# Questions about how something works or whether it happened are never a
# request to act ("工单怎么关闭？", "它的状态更新了吗？").
_QUESTION_FORM = re.compile(
    r"怎么|怎样|如何|为什么|是什么|什么意思|能不能|可以吗|是否|吗|了没|有没有|[？?]|\b(?:how|why|what|whether|did|does|is)\b",
    re.IGNORECASE,
)
# "它的进度怎么样" / "进度如何" ask for a status, not for instructions.
_HOWTO_FORM = re.compile(
    r"怎么(?!样)|怎样|如何(?![？?。]?$)|为什么|是什么|什么意思|\b(?:how|why|what)\b",
    re.IGNORECASE,
)
_CREATE_PATTERN = re.compile(
    r"(?:创建|新建|提交|登记|开立|发起|报障|报修)|\b(?:create|open|file|submit)\b",
    re.IGNORECASE,
)
_CANCEL_PATTERN = re.compile(
    r"^(?:算了|不用了|先不用了?|不需要了|取消|取消吧|没事了|cancel|never ?mind|forget it)[。.!！\s]*$",
    re.IGNORECASE,
)
# State only keeps keys written the way tickets are issued (upper case), so
# "utf-8" in a sentence never becomes a remembered ticket; whether the current
# input names its own ticket is judged case-insensitively like the patterns.
_TICKET_KEY_RE = re.compile(rf"\b({_TICKET_KEY})\b")
_ANY_TICKET_KEY_RE = re.compile(rf"\b({_TICKET_KEY})\b", re.IGNORECASE)
_STATE_TICKET_KEYS = 3

_TOOL_CATALOG = (
    "ticket_lookup: 查询已有 IT 工单的状态和详情",
    "ticket_write: 创建或更新 IT 工单，所有写操作必须等待人工审批",
)


class _ModelRoute(BaseModel):
    """The exact JSON contract accepted from the generation model."""

    model_config = ConfigDict(extra="forbid", strict=True)

    route: AssistantRoute
    task_kind: TaskKind
    ambiguity: AmbiguityKind
    confidence: float = Field(ge=0, le=1)
    reason_code: Literal[
        "information_request",
        "ticket_lookup",
        "ticket_write",
        "ambiguous_action",
        "missing_ticket_target",
        "unsupported_request",
    ]


@dataclass(frozen=True)
class ConversationState:
    """Bounded, validated state a follow-up may lean on (U-01).

    ``ticket_keys`` are most-recent first and come only from the user's own
    turns and from task messages, never from knowledge answers, so a document
    cannot plant the ticket a later "关闭它" acts on.
    """

    ticket_keys: tuple[str, ...] = ()

    @property
    def ticket_key(self) -> str | None:
        return self.ticket_keys[0] if self.ticket_keys else None


def ticket_keys_in(text: str) -> list[str]:
    return [match.group(1) for match in _TICKET_KEY_RE.finditer(text or "")]


def task_ticket_keys(run) -> list[str]:
    """Extract actual ticket identities without consuming task display text."""
    keys = []
    for step in (run.steps if run is not None else ()):
        if step.status != "completed" or step.tool_name not in {"get_ticket", "create_ticket", "update_ticket"}:
            continue
        ticket = (step.result or {}).get("ticket")
        key = ticket.get("key") if isinstance(ticket, dict) else None
        requested = (getattr(step, "arguments", None) or {}).get("ticket_key")
        if requested and requested != key:
            continue
        if isinstance(key, str) and _TICKET_KEY_RE.fullmatch(key):
            keys.append(key)
    return keys


_TICKET_WORD = re.compile(r"工单|单号|ticket|incident", re.IGNORECASE)


def _state_keys(role: str, content: str) -> list[str]:
    # A user who typed "查一下 it-101 工单" meant IT-101; elsewhere only keys
    # written the way tickets are issued count, so "utf-8" never does.
    if role == "user" and _TICKET_WORD.search(content or ""):
        return [match.group(1).upper() for match in _ANY_TICKET_KEY_RE.finditer(content)]
    return ticket_keys_in(content)


def conversation_state_from(messages: list[tuple[str, str, str]]) -> ConversationState:
    """Build state from ``(role, message_kind, content)`` rows, oldest first."""

    keys: list[str] = []
    for role, kind, content in reversed(messages):
        if role != "user" and kind == "chat":
            continue
        for key in reversed(_state_keys(role, content)):
            if key not in keys:
                keys.append(key)
        if len(keys) >= _STATE_TICKET_KEYS:
            break
    return ConversationState(tuple(keys[:_STATE_TICKET_KEYS]))


@dataclass(frozen=True)
class RouteDecision:
    route: AssistantRoute
    reason: str
    requires_write: bool = False
    task_kind: TaskKind = "none"
    ambiguity: AmbiguityKind = "none"
    confidence: float = 0.0
    fallback: bool = False
    # The ticket the turn is about when the input itself does not name one:
    # from a clarification answer or from ConversationState. Object only.
    resolved_ticket_key: str | None = None


def _normalise(text: str) -> str:
    return " ".join(text.strip().split())


def _requires_write(text: str) -> bool:
    return any(pattern.search(text) for pattern in _WRITE_PATTERNS)


def _is_negated_write_request(text: str) -> bool:
    return any(pattern.search(text) for pattern in _NEGATED_WRITE_PATTERNS)


def _parse_exact_json(content: str) -> _ModelRoute:
    # Do not accept prose, markdown fences or partial objects. This makes an
    # invalid provider response fail closed into the deterministic fallback.
    parsed = json.loads((content or "").strip())
    return _ModelRoute.model_validate(parsed)


class AssistantIntentRouter:
    """Route explicit overrides synchronously and auto mode through the model."""

    def follow_up(
        self, user_input: str, state: ConversationState | None = None
    ) -> RouteDecision | None:
        """Deterministic rules that run before any model call (U-01).

        Returns ``None`` when the input is not a cancellation or a follow-up
        these rules understand. The action always comes from the current
        input; state only fills in which ticket is meant.
        """

        text = _normalise(user_input)
        state = state or ConversationState()
        if _CANCEL_PATTERN.match(text):
            return RouteDecision("cancelled", "user_cancelled", confidence=1.0)
        if _is_negated_write_request(text) or _ANY_TICKET_KEY_RE.search(text):
            return None
        known = state.ticket_key
        question = bool(_QUESTION_FORM.search(text))
        howto = bool(_HOWTO_FORM.search(text))
        followup_write = not question and any(
            pattern.search(text) for pattern in _FOLLOWUP_WRITE_PATTERNS
        )
        if followup_write and not _CREATE_PATTERN.search(text):
            if known is None:
                return RouteDecision(
                    "clarify", "missing_ticket_target", ambiguity="missing_target"
                )
            return RouteDecision(
                "task",
                "followup_ticket_write",
                requires_write=True,
                task_kind="ticket_write",
                confidence=1.0,
                resolved_ticket_key=known,
            )
        if howto:
            return None
        followup_read = any(pattern.search(text) for pattern in _FOLLOWUP_READ_PATTERNS)
        lookup = any(pattern.search(text) for pattern in _READ_TASK_PATTERNS)
        if followup_read or lookup:
            if known is None:
                if followup_read and not lookup:
                    return None
                return RouteDecision(
                    "clarify", "missing_ticket_target", ambiguity="missing_target"
                )
            return RouteDecision(
                "task",
                "followup_ticket_lookup",
                task_kind="ticket_lookup",
                confidence=1.0,
                resolved_ticket_key=known,
            )
        if known is not None and any(pattern.search(text) for pattern in _AMBIGUOUS_PATTERNS):
            return RouteDecision(
                "clarify",
                "ambiguous_action",
                ambiguity="missing_action",
                resolved_ticket_key=known,
            )
        return None

    def decide(
        self,
        user_input: str,
        handling: AssistantHandling = "auto",
        *,
        state: ConversationState | None = None,
    ) -> RouteDecision:
        """Compatibility helper used by legacy callers and deterministic tests.

        The HTTP endpoint deliberately calls :meth:`decide_with_model` for
        ``auto``. Keeping this synchronous helper avoids accidentally putting
        a provider call into lower-level code that only needs an override.
        """
        text = _normalise(user_input)
        if handling == "answer":
            return RouteDecision("answer", "user_override_answer", confidence=1.0)
        if handling == "task":
            keys = _ANY_TICKET_KEY_RE.search(text)
            return RouteDecision(
                "task",
                "user_override_task",
                requires_write=_requires_write(text),
                task_kind="ticket_write" if _requires_write(text) else "ticket_lookup",
                confidence=1.0,
                resolved_ticket_key=None if keys else (state.ticket_key if state else None),
            )
        followed = self.follow_up(text, state)
        if followed is not None:
            return followed
        if _is_negated_write_request(text):
            return RouteDecision("answer", "negated_write_request", confidence=1.0)
        if _requires_write(text):
            return RouteDecision(
                "task",
                "explicit_ticket_write",
                requires_write=True,
                task_kind="ticket_write",
                confidence=1.0,
            )
        if any(pattern.search(text) for pattern in _READ_TASK_PATTERNS):
            return RouteDecision(
                "task",
                "explicit_ticket_lookup",
                task_kind="ticket_lookup",
                confidence=1.0,
            )
        if any(pattern.search(text) for pattern in _AMBIGUOUS_PATTERNS):
            return RouteDecision("clarify", "ambiguous_action", ambiguity="action_or_advice")
        return RouteDecision("answer", "default_information_request", confidence=1.0)

    def fallback(self, user_input: str) -> RouteDecision:
        """Conservative provider-failure policy mandated for auto routing."""
        text = _normalise(user_input)
        if _is_negated_write_request(text):
            return RouteDecision(
                "answer",
                "fallback_negated_request",
                confidence=1.0,
                fallback=True,
            )
        if _requires_write(text):
            return RouteDecision(
                "task",
                "fallback_explicit_write",
                requires_write=True,
                task_kind="ticket_write",
                confidence=1.0,
                fallback=True,
            )
        return RouteDecision(
            "clarify",
            "fallback_ambiguous",
            ambiguity="action_or_advice",
            fallback=True,
        )

    async def decide_with_model(
        self,
        user_input: str,
        handling: AssistantHandling,
        *,
        runtime_settings: dict[str, Any],
        state: ConversationState | None = None,
    ) -> RouteDecision:
        """Classify an automatic turn with the workspace generation model.

        The generated object is schema-validated before thresholds are applied.
        Any provider, timeout or schema failure is intentionally indistinguishable
        to the caller and uses the conservative fallback.
        """
        if handling != "auto":
            return self.decide(user_input, handling, state=state)

        text = _normalise(user_input)
        followed = self.follow_up(text, state)
        if followed is not None:
            return followed
        # A direct negation of a write action must never become a task merely
        # because a model overweights the nearby words "工单" or "ticket".
        if _is_negated_write_request(text):
            return RouteDecision(
                "answer",
                "negated_write_request",
                confidence=1.0,
            )

        try:
            result = await get_llm(
                runtime_settings,
                purpose="router",
                max_output_tokens=512,
            ).generate(
                [
                    {
                        "role": "system",
                        "content": (
                            "你是企业知识助手的意图路由器。只判断当前输入，不使用历史、"
                            "检索结果、Memory 或任何外部工具。可用工具目录：\n- "
                            + "\n- ".join(_TOOL_CATALOG)
                            + "\n\n只输出一个严格 JSON 对象，不要 markdown 或解释。"
                            "Schema: {\"route\":\"answer|task|clarify\","
                            "\"task_kind\":\"none|ticket_lookup|ticket_write\","
                            "\"ambiguity\":\"none|action_or_advice|missing_target|unsupported\","
                            "\"confidence\":0到1之间的数值,"
                            "\"reason_code\":\"information_request|ticket_lookup|ticket_write|"
                            "ambiguous_action|missing_ticket_target|unsupported_request\"}。"
                            "只有明确需要查询、创建或更新工单时才选 task；教程、解释、"
                            "排查方法和否定写入要求选 answer；意图不清选 clarify。"
                        ),
                    },
                    {"role": "user", "content": text},
                ],
                temperature=0,
            )
            model = _parse_exact_json(result.content)
        except (UserBudgetExceededError, UserBudgetOverdraftExceededError):
            raise
        except (Exception, ValidationError, json.JSONDecodeError, TypeError, ValueError) as exc:
            # Never log user input. Only the low-cardinality error class is useful
            # operationally and preserves the router's privacy boundary.
            logger.info("Assistant router fallback: %s", type(exc).__name__)
            return self.fallback(text)

        if model.route == "task" and model.confidence < 0.85:
            return RouteDecision(
                "clarify",
                "model_low_confidence_task",
                ambiguity=model.ambiguity if model.ambiguity != "none" else "action_or_advice",
                confidence=model.confidence,
            )
        if model.route == "answer" and model.confidence < 0.70:
            return RouteDecision(
                "clarify",
                "model_low_confidence_answer",
                ambiguity=model.ambiguity if model.ambiguity != "none" else "action_or_advice",
                confidence=model.confidence,
            )
        if model.route == "clarify":
            ambiguity = model.ambiguity if model.ambiguity != "none" else "action_or_advice"
            known = state.ticket_key if state else None
            if ambiguity == "missing_target" and known is not None:
                # The object is known from this conversation; what is missing
                # is what the user wants done with it.
                return RouteDecision(
                    "clarify",
                    model.reason_code,
                    ambiguity="missing_action",
                    confidence=model.confidence,
                    resolved_ticket_key=known,
                )
            return RouteDecision(
                "clarify",
                model.reason_code,
                ambiguity=ambiguity,
                confidence=model.confidence,
            )

        # The planner remains the final tool-policy authority. This flag only
        # determines whether the first planning pass may contain a write tool.
        return RouteDecision(
            model.route,
            model.reason_code,
            requires_write=_requires_write(text),
            task_kind=model.task_kind if model.route == "task" else "none",
            ambiguity=model.ambiguity,
            confidence=model.confidence,
        )
