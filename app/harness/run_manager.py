"""Run 执行器（DEVELOPMENT_SPEC 8.7、14.5，v1.7/v1.8，D44）。

职责：
- 单 worker 线程池（`max_workers=1`）按提交顺序执行 Run：pending 排队期间可被直接
  `pending → cancelled`，worker 认领时在锁内重新校验状态，已取消则跳过；
- 取消注册表 `run_id → CancellationToken`：running 的 Run 走协作式取消（token），
  最终状态与 `run.cancelled` 事件由 worker 在终态阶段写入；
- 启动恢复复用 `repository.study.recover_interrupted_runs`；
- 网关通过 `gateway_factory` 注入（离线测试注入 `FakeModelGateway`），默认按配置创建；
- 本模块不直接写状态机：执行与落库编排在 `app/services/study.py`（延迟导入避免循环）。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from app.config import Settings, get_settings
from app.domain.enums import RunStatus
from app.harness.cancellation import CancellationToken
from app.harness.model_gateway import create_model_gateway, model_gateway_configured

logger = logging.getLogger("app.harness.run_manager")

GatewayFactory = Callable[[], Any]


class RunManager:
    """单 Run 单线程的执行器。`create_run_manager()` 每个应用实例一份。"""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        gateway_factory: GatewayFactory | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._gateway_factory = gateway_factory
        # 【小白导读】为什么线程池 max_workers=1？因为底层 SQLite 是单写者模型，串行执行 Run 可以避免多 Run 并发写库互相抢锁。
        # 类比 Java：这就是单线程 ThreadPoolExecutor 工作队列；要提升并发需外置 Postgres/MySQL + 多 worker / 消息队列。
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="study-run")
        # 可重入：`cancel_run` 在持锁时调用 `request_cancel` → `cancel_token` 会再次取锁。
        # 【为什么是 RLock 可重入锁】cancel_run 可能持有这把锁时又调用内部会再次获取同一把锁的方法；
        # 用普通 Lock 会自己把自己锁死（死锁），RLock 允许同一线程重复加锁。
        self._lock = threading.RLock()
        self._tokens: dict[str, CancellationToken] = {}
        self._pending: set[str] = set()

    # ------------------------------------------------------------------ 能力
    @property
    def settings(self) -> Settings:
        return self._settings

    def update_settings(self, settings: Settings) -> None:
        """M21：设置热更新后替换持有的 settings（后续 Run 使用新配置）。"""
        self._settings = settings

    def available(self) -> bool:
        """是否可创建 Run：注入了测试网关，或 MODEL_* 已配置。"""
        if self._gateway_factory is not None:
            return True
        return model_gateway_configured(self._settings)

    def make_gateway(self) -> Any:
        if self._gateway_factory is not None:
            return self._gateway_factory()
        return create_model_gateway(self._settings)

    def set_gateway_factory(self, factory: GatewayFactory | None) -> None:
        """测试注入脚本化网关（`FakeModelGateway`）；生产不调用。"""
        self._gateway_factory = factory

    # ------------------------------------------------------------------ 生命周期
    def recover_interrupted(self) -> int:
        from app.repository.study import recover_interrupted_runs

        return recover_interrupted_runs()

    def shutdown(self, wait: bool = True) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=False)

    # ------------------------------------------------------------------ 提交
    # 【幂等与隔离】每个 Run 提交时创建独立的 CancellationToken；HTTP 请求线程只负责入队，立刻返回 202，不在请求线程里跑模型。
    def submit(self, run_id: str) -> None:
        """登记取消令牌并排队执行；worker 认领时再次校验 Run 状态。"""
        with self._lock:
            self._tokens[run_id] = CancellationToken()
            self._pending.add(run_id)
        self._executor.submit(self._worker, run_id)

    def submit_resume(self, run_id: str, resume_value: Any) -> None:
        """恢复 awaiting_confirmation 的 Run（M12）：在同一 worker 上排队继续图执行。"""
        with self._lock:
            self._tokens[run_id] = CancellationToken()
        self._executor.submit(self._resume_worker, run_id, resume_value)

    # 【恢复执行】专门处理 resume 的后台入口：先确认 Run 当前仍是 running，再在线程内用 asyncio.run 驱动图恢复逻辑。
    def _resume_worker(self, run_id: str, resume_value: Any) -> None:
        from app.repository import study as study_repo
        from app.repository.db import get_session_factory
        from app.services import study as study_service

        token: CancellationToken | None = None
        with self._lock:
            token = self._tokens.get(run_id)
            with get_session_factory()() as session:
                run = study_repo.get_run(session, run_id)
                if (
                    run is None
                    or run.status != RunStatus.RUNNING.value
                    or token is None
                    or token.cancelled
                ):
                    self._tokens.pop(run_id, None)
                    return
        try:
            asyncio.run(
                study_service.resume_graph_run(
                    run_id,
                    resume_value=resume_value,
                    settings=self._settings,
                    gateway=self.make_gateway(),
                    token=token,
                )
            )
        except Exception:  # noqa: BLE001
            logger.exception("Run resume 异常", extra={"run_id": run_id})
            try:
                study_service.fail_run_unexpected(run_id)
            except Exception:  # noqa: BLE001
                logger.exception("Run resume 收尾失败", extra={"run_id": run_id})
        finally:
            with self._lock:
                self._tokens.pop(run_id, None)

    # ------------------------------------------------------------------ 取消
    def is_pending(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._pending

    def cancel_token(self, run_id: str) -> CancellationToken | None:
        with self._lock:
            return self._tokens.get(run_id)

    def request_cancel(self, run_id: str) -> None:
        """协作式取消 running 的 Run；最终状态由 worker 写。"""
        token = self.cancel_token(run_id)
        if token is not None:
            token.cancel()

    def lock(self) -> threading.Lock:
        return self._lock

    # ------------------------------------------------------------------ worker
    # 【三层并发模型之一：Run 工作线程】在 worker 线程里调 asyncio.run(...) 创建该线程专属的事件循环执行异步 study_service。
    # 【与 FastAPI 的区别】FastAPI 请求处理在 uvicorn 主线程的事件循环里；Run 被丢到这个独立线程单独跑 asyncio.run，
    # 所以用户关页面、断 HTTP 连接，都不会打断后台正在跑的 Run（它是服务端持久化任务，不是请求生命周期内的协程）。
    def _worker(self, run_id: str) -> None:
        from app.repository import study as study_repo
        from app.repository.db import get_session_factory
        from app.services import study as study_service

        token: CancellationToken | None = None
        # 认领：在 manager 锁内校验状态并推进 pending → running，
        # 与 cancel() 的 pending → cancelled 互斥。
        with self._lock:
            self._pending.discard(run_id)
            token = self._tokens.get(run_id)
            with get_session_factory()() as session:
                run = study_repo.get_run(session, run_id)
                if (
                    run is None
                    or run.status != RunStatus.PENDING.value
                    or token is None
                    or token.cancelled
                ):
                    self._tokens.pop(run_id, None)
                    return
                study_repo.transition_run(session, run, RunStatus.RUNNING)
                session.commit()

        try:
            asyncio.run(
                study_service.execute_run(
                    run_id,
                    settings=self._settings,
                    gateway=self.make_gateway(),
                    token=token,
                )
            )
        except Exception:  # noqa: BLE001 - 兜底：worker 不能把 Run 留在 running
            logger.exception("Run 执行异常", extra={"run_id": run_id})
            try:
                study_service.fail_run_unexpected(run_id)
            except Exception:  # noqa: BLE001
                logger.exception("Run 异常收尾失败", extra={"run_id": run_id})
        finally:
            with self._lock:
                self._tokens.pop(run_id, None)


_manager: RunManager | None = None
_manager_lock = threading.Lock()


def create_run_manager(
    settings: Settings | None = None,
    *,
    gateway_factory: GatewayFactory | None = None,
) -> RunManager:
    """每个应用实例（含每个测试临时库）一份执行器。"""
    global _manager
    with _manager_lock:
        if _manager is not None:
            _manager.shutdown(wait=False)
        _manager = RunManager(settings, gateway_factory=gateway_factory)
    return _manager


def get_run_manager() -> RunManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = RunManager()
        return _manager


def reset_run_manager() -> None:
    global _manager
    with _manager_lock:
        if _manager is not None:
            _manager.shutdown(wait=True)
            _manager = None


__all__ = [
    "RunManager",
    "create_run_manager",
    "get_run_manager",
    "reset_run_manager",
]
