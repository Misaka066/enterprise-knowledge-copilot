"""模型 Provider 协议。云(OpenAI 兼容)与本地(Ollama/bge)实现相同接口,运行时按配置切换。"""
import asyncio
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol, runtime_checkable


class ProviderRequestNotSentError(RuntimeError):
    """An internal preflight blocked this attempt before provider dispatch.

    This says nothing about an earlier attempt or its billability. Transport
    errors without proof of non-dispatch must not use this marker.
    """


class ProviderInvalidResponseError(RuntimeError):
    """The provider answered, but not with a model response.

    ``gateway_page`` marks an HTML page (a relay's maintenance or error page):
    no model produced it, so it carries no usage and behaves like an
    unavailable provider. Any other malformed body keeps the conservative
    charge, because a model may have run before the body went wrong.
    """

    code = "provider_invalid_response"

    def __init__(self, reason: str, *, gateway_page: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.gateway_page = gateway_page


class ProviderModelMismatchError(ProviderInvalidResponseError):
    """A governed request received a response naming another model family."""

    code = "provider_model_mismatch"

    def __init__(self) -> None:
        super().__init__(self.code)


@dataclass
class LLMResult:
    content: str
    token_in: int = 0
    token_out: int = 0
    cost: float = 0.0
    raw: dict = field(default_factory=dict)
    # Parts of token_in the provider reported as read from, or written to, its
    # prompt cache. They stay inside token_in; pricing splits them out.
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass
class StreamUsage:
    """The usage a provider reported at the end of a stream, if it did."""

    token_in: int = 0
    token_out: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reported: bool = False
    performance: "ProviderPerformance | None" = None
    stream_state: "StreamState | None" = None


@dataclass(frozen=True)
class StreamState:
    """适配器确认的响应类型及协议完成状态，与计费 usage 独立。

    sse 以 [DONE] 完成；ndjson 以 done:true 完成；json 是完整非流式回包。
    未接入此旁路的旧 Provider 保持 StreamUsage.stream_state=None。
    """

    kind: Literal["sse", "ndjson", "json"]
    completed: bool


@dataclass(frozen=True)
class ProviderPerformance:
    """附加性能合同；None 表示未知，不能以计费估算补齐。

    client_observed_stream_v1 使用 perf_counter，从 delegate.stream dispatch
    到首个非空文本 delta 计 TTFT；首个至最后一个非空 delta 计 output_span。
    TPOT = output_span / (Provider 上报的 token_out - 1)，不是按 chunk 数计。
    包含客户端传输、解析及消费背压，不代表服务端逐 token 的生成时间。
    未上报 usage 或 token_out <= 1 时，仅 TPOT 未知；TTFT 不依赖 token 数。
    usage_source 标识原有计费 token 字段的来源；provider_token_out 仅保留
    完整流的 Provider 上报值。已接入 StreamState 的适配器还须确认协议终止；
    JSON 降级不计流式性能。旧 Provider 无协议旁路时仍以迭代器正常结束为准。
    """

    provider_ttft_ms: float | None = None
    provider_tpot_ms: float | None = None
    provider_output_span_ms: float | None = None
    provider_token_out: int | None = None
    provider_ttft_reason: str = "not_measured"
    provider_tpot_reason: str = "not_measured"
    provider_timing_basis: str | None = None
    usage_source: str = "unknown"


@dataclass
class StreamMeasurement:
    usage: StreamUsage
    dispatched_at: float
    first_delta_at: float | None = None
    last_delta_at: float | None = None
    completed: bool = False
    failure_reason: str = "stream_incomplete"

    def observe(self, delta: str) -> None:
        if delta:
            now = time.perf_counter()
            if self.first_delta_at is None:
                self.first_delta_at = now
            self.last_delta_at = now

    def performance(self) -> ProviderPerformance:
        # 内层（更接近原始 Provider）的测量优先，排除外层预算与重试等待。
        result = self.usage.performance or ProviderPerformance(
            provider_timing_basis="client_observed_stream_v1",
            usage_source=(
                "provider_reported" if self.usage.reported
                else "local_estimate" if self.completed else "unknown"
            ),
        )
        if not self.completed:
            return replace(
                result,
                provider_ttft_ms=None,
                provider_tpot_ms=None,
                provider_output_span_ms=None,
                provider_token_out=None,
                provider_ttft_reason=self.failure_reason,
                provider_tpot_reason=self.failure_reason,
                usage_source="unknown",
            )
        state = self.usage.stream_state
        if state is not None and (not state.completed or state.kind == "json"):
            reason = "stream_incomplete" if not state.completed else "non_streaming"
            return replace(
                result,
                provider_ttft_ms=None,
                provider_tpot_ms=None,
                provider_output_span_ms=None,
                provider_token_out=None,
                provider_ttft_reason=reason,
                provider_tpot_reason=reason,
            )
        if self.usage.performance is not None:
            return result
        token_out = self.usage.token_out if self.usage.reported else None
        if self.first_delta_at is None or self.last_delta_at is None:
            return replace(
                result, provider_token_out=token_out,
                provider_ttft_reason="no_nonempty_delta",
                provider_tpot_reason="no_nonempty_delta",
            )
        span_ms = max(0.0, (self.last_delta_at - self.first_delta_at) * 1000)
        return replace(
            result,
            provider_ttft_ms=max(0.0, (self.first_delta_at - self.dispatched_at) * 1000),
            provider_output_span_ms=span_ms,
            provider_token_out=token_out,
            provider_ttft_reason="measured",
            provider_tpot_ms=span_ms / (token_out - 1) if token_out is not None and token_out > 1
            else None,
            provider_tpot_reason=(
                "usage_not_reported" if token_out is None
                else "insufficient_output_tokens" if token_out <= 1 else "measured"
            ),
        )


# A stream yields text only, so the provider hands its final usage to the
# metering layers above it through this side channel. Each collector is bound
# to the task that opened it, so a task spawned mid-stream cannot report into
# a sink it merely inherited.
_stream_usage_sinks: ContextVar[tuple[tuple[object, StreamUsage], ...]] = ContextVar(
    "stream_usage_sinks", default=()
)


def _current_task() -> object:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@contextmanager
def collect_stream_usage() -> Iterator[StreamUsage]:
    sink = StreamUsage()
    token = _stream_usage_sinks.set((*_stream_usage_sinks.get(), (_current_task(), sink)))
    try:
        yield sink
    finally:
        try:
            _stream_usage_sinks.reset(token)
        except ValueError:
            # The stream was finalised in another context; that context's
            # copy of the stack dies with it.
            pass


def report_stream_usage(
    *, token_in: int, token_out: int, cache_read_tokens: int = 0, cache_write_tokens: int = 0
) -> None:
    task = _current_task()
    for owner, sink in _stream_usage_sinks.get():
        if owner is task:
            sink.token_in = token_in
            sink.token_out = token_out
            sink.cache_read_tokens = cache_read_tokens
            sink.cache_write_tokens = cache_write_tokens
            sink.reported = True


def report_stream_state(*, kind: Literal["sse", "ndjson", "json"], completed: bool) -> None:
    """仅传递协议证据，不改变 usage.reported、输出或原有计费/异常语义。"""
    task = _current_task()
    state = StreamState(kind, completed)
    for owner, sink in _stream_usage_sinks.get():
        if owner is task:
            sink.stream_state = state


@contextmanager
def measure_stream_performance() -> Iterator[StreamMeasurement]:
    """紧邻 stream dispatch 使用；保留 usage 通道的嵌套和同任务隔离规则。"""
    with collect_stream_usage() as usage:
        measurement = StreamMeasurement(usage, time.perf_counter())
        try:
            yield measurement
        except BaseException as exc:
            measurement.failure_reason = (
                "stream_incomplete" if isinstance(exc, (GeneratorExit, asyncio.CancelledError))
                else "stream_failed"
            )
            raise
        finally:
            performance = measurement.performance()
            task = _current_task()
            for owner, sink in _stream_usage_sinks.get():
                if owner is task and sink is not usage:
                    sink.performance = performance


@dataclass
class CallUsage:
    """Tokens an embedding or rerank provider reported for one metered call."""

    token_in: int = 0
    token_out: int = 0
    reported: bool = False


# Embedding and rerank calls return vectors or scores, not an LLMResult, so
# their provider-reported usage travels up the same way as a stream's. A
# batched embedding reports once per request, so reports add up; the channel
# is separate from the stream one, whose last report wins.
_call_usage_sinks: ContextVar[tuple[tuple[object, CallUsage], ...]] = ContextVar(
    "call_usage_sinks", default=()
)


@contextmanager
def collect_call_usage() -> Iterator[CallUsage]:
    sink = CallUsage()
    token = _call_usage_sinks.set((*_call_usage_sinks.get(), (_current_task(), sink)))
    try:
        yield sink
    finally:
        try:
            _call_usage_sinks.reset(token)
        except ValueError:
            pass


def report_call_usage(*, token_in: int, token_out: int = 0) -> None:
    task = _current_task()
    for owner, sink in _call_usage_sinks.get():
        if owner is task:
            sink.token_in += token_in
            sink.token_out += token_out
            sink.reported = True


@runtime_checkable
class EmbeddingProvider(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]:
        """返回每段文本的向量。"""
        ...


@runtime_checkable
class LLMProvider(Protocol):
    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        ...

    def stream(self, messages: list[dict], **kwargs) -> AsyncIterator[str]:
        ...


@runtime_checkable
class RerankProvider(Protocol):
    async def rerank(self, query: str, docs: list[str]) -> list[float]:
        """返回每个 doc 相对 query 的相关性分数(与 docs 等长)。"""
        ...


@runtime_checkable
class OcrProvider(Protocol):
    async def extract_text(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        """从图片/扫描页中抽取文字。"""
        ...


@runtime_checkable
class VisionProvider(Protocol):
    async def describe_image(self, image_bytes: bytes, *, filename: str = "") -> LLMResult:
        """生成图片/图表的可检索描述。"""
        ...
