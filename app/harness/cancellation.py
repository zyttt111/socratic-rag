"""Run 取消令牌（DEVELOPMENT_SPEC 9.6，v1.5）。

取消是**协作式**的：Loop、工具调度与本层都必须在关键点检查。
M9 只提供令牌与检查函数；谁在什么时候取消由 M10/M11 决定。
"""

from __future__ import annotations

import threading


class CancellationToken:
    """线程安全的一次性取消标记。

    - 一旦取消不可撤销（避免状态在恢复后又出现半完成 Run）；
    - `wait()` 供线程池 worker 轮询；`check()` 抛 `CancelledError` 供同步路径快速退出。
    """

    def __init__(self) -> None:
        self._event = threading.Event()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        self._event.set()

    def check(self) -> None:
        if self._event.is_set():
            raise CancelledError()

    def wait(self, timeout: float) -> bool:
        """等待取消；返回 True 表示已取消。不修改状态。"""
        return self._event.wait(timeout)


class CancelledError(Exception):
    """已取消；Tool Runtime 会把它映射为 `CANCELLED`，不会抛给模型。"""
