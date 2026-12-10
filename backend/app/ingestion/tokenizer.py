"""轻量 token 估算(核心链路自研,不引入 tiktoken)。

中英混排经验估算:CJK 字符约 1 token/字,其余按 ~4 字符/token。
仅用于切片预算控制,不要求与具体模型 BPE 完全一致。
"""
import math


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF  # CJK 统一表意文字
        or 0x3400 <= code <= 0x4DBF  # 扩展 A
        or 0x3040 <= code <= 0x30FF  # 日文假名
        or 0xAC00 <= code <= 0xD7AF  # 韩文音节
        or 0xF900 <= code <= 0xFAFF  # CJK 兼容表意文字
    )


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if _is_cjk(ch))
    other = len(text) - cjk
    return cjk + math.ceil(other / 4)
