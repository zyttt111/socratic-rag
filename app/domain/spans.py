"""Span 坐标服务：文本哈希、精确截取与完整性校验。

这是全项目唯一允许从 Block 文本产生引文的地方（DEVELOPMENT_SPEC 第 6.4、8.4 节）。
"""

import hashlib

QUOTE_HASH_PREFIX = "sha256:"


def text_hash(text: str) -> str:
    return f"{QUOTE_HASH_PREFIX}{hashlib.sha256(text.encode('utf-8')).hexdigest()}"


def slice_span(text: str, start: int, end: int) -> str:
    """按 Block 内字符偏移精确截取。

    负数和越界一律拒绝，不做静默修正——坐标错误必须显式失败。
    """
    if start < 0 or end < 0:
        raise ValueError("span offsets must be non-negative")
    if start >= end:
        raise ValueError("span start must be < span end")
    if end > len(text):
        raise ValueError("span end exceeds block text length")
    return text[start:end]


def verify_span(text: str, start: int, end: int, quote_hash: str) -> bool:
    """校验 sha256(block.text[start:end]) == quote_hash。"""
    try:
        quote = slice_span(text, start, end)
    except ValueError:
        return False
    return text_hash(quote) == quote_hash
