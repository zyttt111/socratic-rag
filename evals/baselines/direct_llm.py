"""Baseline A：直接 LLM（DEVELOPMENT_SPEC 17.5）。

只给问题与孤立选段，不给工具。
"""

from __future__ import annotations

from evals.baselines.runners import CaseRunContext, run_direct_llm

__all__ = ["CaseRunContext", "run_direct_llm"]
