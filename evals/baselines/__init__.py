"""M18 三组 Runner（DEVELOPMENT_SPEC 17.5、17.8.3）。

实现集中在 `runners.py`；本文件只做公共导出，避免调用方关心拆分细节。
"""

from __future__ import annotations

from evals.baselines.runners import (
    CaseRunContext,
    RunnerConfig,
    ScriptedGateway,
    run_direct_llm,
    run_full_system,
    run_naive_rag,
)

__all__ = [
    "CaseRunContext",
    "RunnerConfig",
    "ScriptedGateway",
    "run_direct_llm",
    "run_full_system",
    "run_naive_rag",
]
