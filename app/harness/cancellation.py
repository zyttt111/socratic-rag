"""Run 取消令牌（DEVELOPMENT_SPEC 9.6，v1.5）。

取消是**协作式**的：Loop、工具调度与本层都必须在关键点检查。
M9 只提供令牌与检查函数；谁在什么时候取消由 M10/M11 决定。
"""

from __future__ import annotations

import asyncio
import threading


# 【小白导读】跨线程取消令牌：本质是对 threading.Event 的一层薄封装。
# 为什么用 threading.Event 而不是 asyncio.Event？因为 Run 跑在 worker 线程的事件循环里，
# 而取消请求来自 FastAPI 的另一个线程；threading.Event 天然跨线程安全，不会绑错事件循环。
class CancellationToken:
    """线程安全的一次性取消标记。

    - 一旦取消不可撤销（避免状态在恢复后又出现半完成 Run）；
    - `wait()` 供线程池 worker 轮询；`check()` 抛 `CancelledError` 供同步路径快速退出；
    - `wait_async()` 供事件循环侧与模型/工具等待并发挂起，取消时立即唤醒。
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

    # 【面试点】异步等待一个线程 Event：不阻塞当前事件循环，每 50ms 醒来查一次标志位。
    # 代价是取消信号最多有约 poll_interval（默认 50ms）的感知延迟；好处是实现简单、无跨循环唤醒风险。
    async def wait_async(self, poll_interval: float = 0.05) -> bool:
        """异步等待取消：每 `poll_interval` 秒检查一次，返回 True 表示已取消。"""
        while not self._event.is_set():
            await asyncio.sleep(poll_interval)
        return True


class CancelledError(Exception):
    """已取消；Tool Runtime 会把它映射为 `CANCELLED`，不会抛给模型。"""
