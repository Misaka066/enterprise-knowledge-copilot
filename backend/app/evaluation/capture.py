"""评测调用方用 capture_replay_inputs() 包住单轮 engine.stream，再持久化 snapshot()。

snapshot 返回 {module_inputs, module_invocations}。前者只包含恰好执行一次的模块，
后者保留所有调用的顺序（含纠正轮），供回放显式选择或整体展开。仅复制实际边界
输入，不保存 runtime/凭据，不从最终答案反推输入。未开启捕录时不复制或序列化。
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, field, is_dataclass
from typing import Any, Iterator
from uuid import UUID


def _json_value(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return _json_value(asdict(value))
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return deepcopy(value)


def _task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@dataclass
class ReplayCapture:
    _owner: object = field(default_factory=_task)
    _inputs: dict[str, list[dict]] = field(default_factory=dict)

    def snapshot(self) -> dict:
        return deepcopy({
            "module_inputs": {module: rows[0] for module, rows in self._inputs.items() if len(rows) == 1},
            "module_invocations": self._inputs,
        })


_capture: ContextVar[ReplayCapture | None] = ContextVar("evaluation_replay_capture", default=None)


@contextmanager
def capture_replay_inputs() -> Iterator[ReplayCapture]:
    capture = ReplayCapture()
    token = _capture.set(capture)
    try:
        yield capture
    finally:
        _capture.reset(token)


def record_module_input(module: str, **inputs: Any) -> None:
    capture = _capture.get()
    if capture is not None and capture._owner is _task():
        capture._inputs.setdefault(module, []).append(_json_value(inputs))


def replay_capture_active() -> bool:
    capture = _capture.get()
    return capture is not None and capture._owner is _task()


def update_prepared_messages(module: str, messages: list[dict]) -> None:
    """ConfiguredLLM._request 在准备好实际消息后调用；更新最后一次边界，不新增调用。

    当前任务未捕录该模块时忽略，避免 Judge/无捕录调用污染其他模块或伪造阶段。
    """
    capture = _capture.get()
    if capture is not None and capture._owner is _task():
        rows = capture._inputs.get(module)
        if rows:
            rows[-1]["messages"] = _json_value(messages)
