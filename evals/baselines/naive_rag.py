"""Baseline B：朴素 RAG（DEVELOPMENT_SPEC 17.5）。

固定 Block 上下文 + Top-K + 直接生成；不经过 Span 证据机制。
"""

from __future__ import annotations

from evals.baselines.runners import CaseRunContext, run_naive_rag

__all__ = ["CaseRunContext", "run_naive_rag"]
