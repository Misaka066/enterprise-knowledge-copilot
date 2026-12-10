"""Single governed entry point for provider calls and budget lifecycle."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import asdict, dataclass
from typing import Any, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.tokenizer import estimate_tokens
from app.observability.context import request_id as current_request_id
from app.observability.cost_context import (
    current_cost_attribution,
    next_provider_call_sequence,
)
from app.providers.base import LLMProvider, LLMResult, measure_stream_performance
from app.providers.billing import unbilled_failure_reason


T = TypeVar("T")

# Deterministic ledger identities for attributed calls. Random UUIDs remain only
# for ephemeral probes that never participate in turn-level idempotency.
_PROVIDER_CALL_NAMESPACE = uuid.UUID("6b1f0c3e-2d8a-4f91-9c5e-0a7b4d2e8f13")


def _stable_uuid(kind: str, key: str) -> uuid.UUID:
    return uuid.uuid5(_PROVIDER_CALL_NAMESPACE, f"{kind}:{key}")


@dataclass(frozen=True)
class ProviderCallContext:
    """Stable identity and attribution attached to one logical provider call."""

    workspace_id: uuid.UUID | None
    user_id: uuid.UUID | None
    purpose: str
    request_id: str
    idempotency_key: str
    provider_call_id: uuid.UUID
    reservation_id: uuid.UUID
    conversation_id: uuid.UUID | None = None
    agent_run_id: uuid.UUID | None = None
    allow_user_budget_overdraft: bool = False

    @classmethod
    def current(
        cls,
        *,
        purpose: str,
        idempotency_key: str | None = None,
        request_id: str | None = None,
    ) -> ProviderCallContext:
        attribution = current_cost_attribution()
        resolved_request_id = (
            request_id
            or attribution.request_id
            or current_request_id()
            or str(uuid.uuid4())
        )
        logical_key = (attribution.logical_request_key or "").strip()
        explicit_key = (idempotency_key or attribution.idempotency_key or "").strip()
        if explicit_key:
            resolved_idempotency_key = explicit_key
            provider_call_id = _stable_uuid("provider_call", resolved_idempotency_key)
            reservation_id = _stable_uuid("reservation", resolved_idempotency_key)
        elif logical_key:
            sequence = next_provider_call_sequence(
                logical_request_key=logical_key,
                purpose=purpose,
            )
            # Ingest jobs keep one logical key across bounded retries. Folding the
            # persisted attempt into the key gives every attempt its own ledger
            # identity, so a retry reserves fresh instead of replaying attempt 1's
            # settled entry and masking the original provider error.
            attempt = attribution.logical_request_attempt
            attempt_segment = f":{attempt}" if attempt is not None else ""
            resolved_idempotency_key = (
                f"{logical_key}{attempt_segment}:{purpose}:{sequence}"
            )
            provider_call_id = _stable_uuid("provider_call", resolved_idempotency_key)
            reservation_id = _stable_uuid("reservation", resolved_idempotency_key)
        else:
            # Background probes and unattributed tooling keep ephemeral ids.
            resolved_idempotency_key = (
                f"{resolved_request_id}:{purpose}:{uuid.uuid4()}"
            )
            provider_call_id = uuid.uuid4()
            reservation_id = uuid.uuid4()
        return cls(
            workspace_id=attribution.workspace_id,
            user_id=attribution.user_id,
            purpose=purpose,
            request_id=resolved_request_id,
            idempotency_key=resolved_idempotency_key,
            provider_call_id=provider_call_id,
            reservation_id=reservation_id,
            conversation_id=attribution.conversation_id,
            agent_run_id=attribution.agent_run_id,
            allow_user_budget_overdraft=attribution.allow_user_budget_overdraft,
        )

    def validate(self, *, require_identity: bool = True) -> None:
        if not self.purpose.strip():
            raise ValueError("provider_call_purpose_required")
        if not self.request_id.strip():
            raise ValueError("provider_call_request_id_required")
        if not self.idempotency_key.strip():
            raise ValueError("provider_call_idempotency_key_required")
        if require_identity and (self.workspace_id is None or self.user_id is None):
            raise RuntimeError("provider_call_identity_required")


class ProviderGateway:
    """Own reservation, invocation, settlement, and release for paid providers."""

    async def preflight(
        self,
        context: ProviderCallContext,
        *,
        db: AsyncSession | None = None,
        require_identity: bool = True,
    ) -> None:
        context.validate(require_identity=require_identity)
        if db is not None and context.user_id is not None:
            from app.observability.budget import preflight_user_budget

            await preflight_user_budget(
                db,
                context.user_id,
                allow_overdraft=context.allow_user_budget_overdraft,
            )

    async def reserve(
        self,
        *,
        context: ProviderCallContext,
        runtime_settings: dict[str, Any],
        provider: str,
        model: str,
        payload: Any,
        max_output_tokens: int,
        session_factory: Callable[[], Any],
    ):
        """在模型调用前预留费用，同时校验评测任务的执行令牌与单任务预算。

        用户/工作区预留成功后才登记任务预留；后者失败时释放前者并传播异常，
        确保没有越过预算的模型调用。session_factory 提供独立费用事务。"""
        from app.observability.budget import reserve_model_cost

        require_identity = bool(runtime_settings.get("workspace_id"))
        await self.preflight(context, require_identity=require_identity)
        reservation = await reserve_model_cost(
            runtime_settings=runtime_settings,
            purpose=context.purpose,
            provider=provider,
            model=model,
            payload=payload,
            max_output_tokens=max_output_tokens,
            provider_call_id=context.provider_call_id,
            reservation_id=context.reservation_id,
            request_id=context.request_id,
            idempotency_key=context.idempotency_key,
            session_factory=session_factory,
        )
        from app.worker.evaluation import task_reserve
        try:
            await task_reserve(reservation)
        except BaseException:
            await self.release(reservation, session_factory=session_factory)
            raise
        return reservation

    async def settle(
        self,
        reservation,
        *,
        result: LLMResult | None = None,
        token_in: int | None = None,
        token_out: int | None = None,
        charge_full: bool = False,
        unbilled: bool = False,
        reason: str | None = None,
        session_factory: Callable[[], Any],
    ) -> float | None:
        """结算已发起调用并同步任务费用，返回实际费用或未知值 None。

        缺少 usage 不伪造零费用；底层账本按既有规则保留未知预留。
        结果有真实费用时才更新 result.cost，结算身份保持幂等。"""
        from app.observability.budget import settle_model_cost

        if result is not None:
            has_usage = result.token_in > 0 or result.token_out > 0
            token_in = result.token_in if has_usage else None
            token_out = result.token_out if has_usage else None
            charge_full = not has_usage
            reason = reason or (None if has_usage else "missing_usage")
        actual = await settle_model_cost(
            reservation,
            token_in=token_in,
            token_out=token_out,
            cache_read_tokens=result.cache_read_tokens if result is not None and token_in is not None else None,
            cache_write_tokens=result.cache_write_tokens if result is not None and token_in is not None else None,
            charge_full=charge_full,
            unbilled=unbilled,
            reason=reason,
            session_factory=session_factory,
        )
        from app.worker.evaluation import task_settle
        await task_settle(reservation, actual)
        if result is not None and actual is not None:
            result.cost = float(actual)
        return float(actual) if actual is not None else None

    async def release(
        self,
        reservation,
        *,
        reason: str = "released_before_provider_call",
        session_factory: Callable[[], Any],
    ) -> float | None:
        """Release a reservation only when no attempt did billable work."""

        return await self.settle(
            reservation,
            token_in=0,
            token_out=0,
            unbilled=True,
            reason=reason,
            session_factory=session_factory,
        )

    async def charge_failure(
        self,
        reservation,
        *,
        reason: str,
        session_factory: Callable[[], Any],
    ) -> None:
        try:
            await self.settle(
                reservation,
                charge_full=True,
                reason=reason,
                session_factory=session_factory,
            )
        except Exception:  # noqa: BLE001 - preserve the original provider error
            import logging

            logging.getLogger(__name__).exception(
                "Failed to settle provider reservation %s", reservation.entry_id
            )

    async def settle_failure(
        self,
        reservation,
        exc: BaseException,
        *,
        reason: str,
        session_factory: Callable[[], Any],
        output_emitted: bool = False,
    ) -> None:
        """Charge a failed call in full unless every attempt provably did no
        billable work (see :mod:`app.providers.billing`); a stream that already
        delivered text is always charged."""

        unbilled = None if output_emitted else unbilled_failure_reason(exc)
        if unbilled is None:
            await self.charge_failure(
                reservation, reason=reason, session_factory=session_factory
            )
            return
        try:
            await self.release(
                reservation,
                reason=f"provider_not_billed:{unbilled}",
                session_factory=session_factory,
            )
        except Exception:  # noqa: BLE001 - preserve the original provider error
            import logging

            logging.getLogger(__name__).exception(
                "Failed to release provider reservation %s", reservation.entry_id
            )

    async def generate(
        self,
        delegate: LLMProvider,
        *,
        context: ProviderCallContext,
        runtime_settings: dict[str, Any],
        provider: str,
        model: str,
        messages: list[dict],
        max_output_tokens: int,
        session_factory: Callable[[], Any],
        options: dict[str, Any] | None = None,
    ) -> LLMResult:
        reservation = await self.reserve(
            context=context,
            runtime_settings=runtime_settings,
            provider=provider,
            model=model,
            payload={"messages": messages},
            max_output_tokens=max_output_tokens,
            session_factory=session_factory,
        )
        try:
            result = await delegate.generate(
                messages,
                **{**(options or {}), "max_tokens": max_output_tokens},
            )
        except BaseException as exc:
            await self.settle_failure(
                reservation,
                exc,
                reason=f"provider_error:{type(exc).__name__}",
                session_factory=session_factory,
            )
            raise
        await self.settle(reservation, result=result, session_factory=session_factory)
        return result

    async def stream(
        self,
        delegate: LLMProvider,
        *,
        context: ProviderCallContext,
        runtime_settings: dict[str, Any],
        provider: str,
        model: str,
        messages: list[dict],
        max_output_tokens: int,
        session_factory: Callable[[], Any],
        options: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        reservation = await self.reserve(
            context=context,
            runtime_settings=runtime_settings,
            provider=provider,
            model=model,
            payload={"messages": messages},
            max_output_tokens=max_output_tokens,
            session_factory=session_factory,
        )
        chunks: list[str] = []
        try:
            with measure_stream_performance() as measurement:
                usage = measurement.usage
                delegate_stream = delegate.stream(
                    messages,
                    **{**(options or {}), "max_tokens": max_output_tokens},
                )
                async with aclosing(delegate_stream):
                    async for delta in delegate_stream:
                        measurement.observe(delta)
                        chunks.append(delta)
                        yield delta
                measurement.completed = True
        except BaseException as exc:
            await self.settle_failure(
                reservation,
                exc,
                reason=(
                    "stream_missing_usage"
                    if isinstance(exc, (GeneratorExit, asyncio.CancelledError))
                    else f"provider_stream_error:{type(exc).__name__}"
                ),
                session_factory=session_factory,
                output_emitted=bool(chunks),
            )
            raise
        result = (
            LLMResult(
                content="".join(chunks),
                token_in=usage.token_in,
                token_out=usage.token_out,
                raw={"streamed": True, "usage_estimated": False},
                cache_read_tokens=usage.cache_read_tokens,
                cache_write_tokens=usage.cache_write_tokens,
            )
            if usage.reported
            else LLMResult(
                content="".join(chunks),
                token_in=estimate_tokens(json.dumps(messages, ensure_ascii=False, default=str)),
                token_out=estimate_tokens("".join(chunks)),
                raw={"streamed": True, "usage_estimated": True},
            )
        )
        result.raw.update(asdict(measurement.performance()))
        await self.settle(
            reservation,
            result=result,
            # Marks a settlement priced on the local estimate, so the ledger
            # tells it apart from one on the provider's own counts.
            reason=None if usage.reported else "stream_usage_estimated",
            session_factory=session_factory,
        )

    async def invoke(
        self,
        operation: Callable[[], Awaitable[T]],
        *,
        context: ProviderCallContext,
        runtime_settings: dict[str, Any],
        provider: str,
        model: str,
        payload: Any,
        max_output_tokens: int,
        session_factory: Callable[[], Any],
        result_usage: Callable[[T], tuple[int | None, int | None]] | None = None,
    ) -> T:
        reservation = await self.reserve(
            context=context,
            runtime_settings=runtime_settings,
            provider=provider,
            model=model,
            payload=payload,
            max_output_tokens=max_output_tokens,
            session_factory=session_factory,
        )
        try:
            result = await operation()
        except BaseException as exc:
            await self.settle_failure(
                reservation,
                exc,
                reason=f"provider_error:{type(exc).__name__}",
                session_factory=session_factory,
            )
            raise
        if isinstance(result, LLMResult):
            await self.settle(
                reservation,
                result=result,
                session_factory=session_factory,
            )
        elif result_usage is None:
            await self.settle(
                reservation,
                charge_full=True,
                reason="missing_usage",
                session_factory=session_factory,
            )
        else:
            token_in, token_out = result_usage(result)
            await self.settle(
                reservation,
                token_in=token_in,
                token_out=token_out,
                charge_full=token_in is None or token_out is None,
                reason=("missing_usage" if token_in is None or token_out is None else None),
                session_factory=session_factory,
            )
        return result


provider_gateway = ProviderGateway()


# Application modules import providers from this gateway module. The registry
# remains a compatibility layer for tests and third-party extensions.
def get_llm(*args: Any, **kwargs: Any):
    from app.providers.registry import get_llm as registry_get_llm

    return registry_get_llm(*args, **kwargs)


def get_embedder(*args: Any, **kwargs: Any):
    from app.providers.registry import get_embedder as registry_get_embedder

    return registry_get_embedder(*args, **kwargs)


def get_reranker(*args: Any, **kwargs: Any):
    from app.providers.registry import get_reranker as registry_get_reranker

    return registry_get_reranker(*args, **kwargs)


def get_ocr_provider(*args: Any, **kwargs: Any):
    from app.providers.registry import get_ocr_provider as registry_get_ocr_provider

    return registry_get_ocr_provider(*args, **kwargs)


def get_vision_provider(*args: Any, **kwargs: Any):
    from app.providers.registry import get_vision_provider as registry_get_vision_provider

    return registry_get_vision_provider(*args, **kwargs)
