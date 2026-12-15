"""Prompt 加载与渲染（CLAUDE.md 第 5 条）。

- P0 只维护 `zh`；文件位于 `app/agent/prompts/zh/`；
- 占位符固定为 `{question}` / `{context}` / `{history}`，禁止 f-string 硬编码正文；
- 加载时校验占位符集合，未知占位符或缺失文件直接报错，不静默降级。
"""

from __future__ import annotations

import re
from functools import cache
from pathlib import Path

PROMPT_ROOT = Path(__file__).resolve().parent
ALLOWED_PLACEHOLDERS = frozenset({"question", "context", "history"})
_PLACEHOLDER = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


class PromptError(ValueError):
    """Prompt 缺失或占位符不合法。"""


def prompt_path(name: str, language: str = "zh") -> Path:
    return PROMPT_ROOT / language / f"{name}.md"


@cache
def load_prompt(name: str, language: str = "zh") -> str:
    path = prompt_path(name, language)
    if not path.is_file():
        raise PromptError(f"Prompt 文件不存在：{path}")
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise PromptError(f"Prompt 文件为空：{path}")
    return text


def placeholders(template: str) -> frozenset[str]:
    return frozenset(_PLACEHOLDER.findall(template))


def validate_placeholders(template: str, name: str = "") -> None:
    found = placeholders(template)
    unknown = found - ALLOWED_PLACEHOLDERS
    if unknown:
        raise PromptError(
            f"Prompt {name or '<inline>'} 含未登记占位符：{sorted(unknown)}；"
            f"只允许 {sorted(ALLOWED_PLACEHOLDERS)}"
        )


def render_prompt(name: str, *, language: str = "zh", **values: str) -> str:
    """加载并渲染 prompt；缺失的占位符值显式失败，不用空串掩盖。"""
    template = load_prompt(name, language)
    validate_placeholders(template, name)
    expected = placeholders(template)
    missing = expected - set(values)
    extra = set(values) - expected
    if missing:
        raise PromptError(f"Prompt {name} 缺少占位符值：{sorted(missing)}")
    if extra:
        raise PromptError(f"Prompt {name} 收到未使用占位符：{sorted(extra)}")
    return template.format(**values)


__all__ = [
    "ALLOWED_PLACEHOLDERS",
    "PROMPT_ROOT",
    "PromptError",
    "load_prompt",
    "placeholders",
    "prompt_path",
    "render_prompt",
    "validate_placeholders",
]
