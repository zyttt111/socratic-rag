"""System C：本项目全流程（DEVELOPMENT_SPEC 17.5）。

Canonical Blocks、混合检索、邻段读取、证据校验——通过现有 Study 服务执行。
"""

from __future__ import annotations

from evals.baselines.runners import CaseRunContext, run_full_system

__all__ = ["CaseRunContext", "run_full_system"]
