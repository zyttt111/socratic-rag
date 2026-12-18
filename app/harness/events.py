"""Harness 事件（DEVELOPMENT_SPEC 9.7、8.7、16.1，v1.5）。

- `agent_events`（SQLite）是事实源；`sequence` 在同一 Run 内连续、唯一、只追加；
- JSONL（`{data}/logs/agent_events.jsonl`）是调试镜像；写失败只记日志，不影响 Run；
- payload 进入存储前统一经 `redact()`，密钥不落盘（CLAUDE.md 第 1 条同类原则）。
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.domain.models import AgentEventEnvelope
from app.logging import redact
from app.repository.models import AgentEvent

logger = logging.getLogger("app.harness.events")

EVENT_TYPES: frozenset[str] = frozenset(
    {
        "run.started",
        "run.status_changed",
        "run.resumed",
        "model.started",
        "model.completed",
        "tool.started",
        "tool.finished",
        "evidence.collected",
        "answer.validation_failed",
        "answer.ready",
        "memory.proposed",
        "run.awaiting_confirmation",
        "run.completed",
        "run.failed",
        "run.cancelled",
    }
)


class EventError(Exception):
    """事件写入失败；`code` 与 spec 9.4 对齐，供 Run 记录 `error_code`。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _sanitize(value: Any) -> Any:
    """递归脱敏 payload 中的字符串；非字符串原样保留（JSON 已约束可序列化类型）。"""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {str(key): _sanitize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    return value


class EventStore(Protocol):
    def append(self, run_id: str, sequence: int, event_type: str, payload: dict[str, Any]) -> None:
        """写入一条事件（幂等性由 `(run_id, sequence)` 唯一约束保证）。"""
        ...

    def next_sequence(self, run_id: str) -> int:
        """返回该 Run 的下一个 `sequence`（当前最大值 + 1；无事件时 0）。"""
        ...


class SqliteEventStore:
    """基于 `agent_events` 的追加式存储。

    `session_factory` 必须每次返回新 Session；本类不共享外部请求 Session。
    """

    def __init__(self, session_factory: Callable[[], Session] | sessionmaker[Session]):
        self._factory = session_factory

    def _session(self) -> Session:
        return self._factory()

    def next_sequence(self, run_id: str) -> int:
        session = self._session()
        try:
            current = session.execute(
                select(func.max(AgentEvent.sequence)).where(AgentEvent.run_id == run_id)
            ).scalar()
            return 0 if current is None else int(current) + 1
        finally:
            session.close()

    def append(self, run_id: str, sequence: int, event_type: str, payload: dict[str, Any]) -> None:
        if event_type not in EVENT_TYPES:
            raise EventError("INTERNAL_ERROR", f"未在 spec 9.7 登记的事件类型：{event_type}")
        session = self._session()
        try:
            session.add(
                AgentEvent(
                    id=f"evt_{run_id}_{sequence}",
                    run_id=run_id,
                    sequence=sequence,
                    event_type=event_type,
                    payload=_sanitize(payload),
                )
            )
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            raise EventError("INTERNAL_ERROR", "事件序号冲突，已拒绝重复写入。") from exc
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            raise EventError("INTERNAL_ERROR", "事件写入失败。") from exc
        finally:
            session.close()

    def find_by_dedupe_key(
        self, run_id: str, dedupe_key: str
    ) -> AgentEventEnvelope | None:
        """按 payload 内的 `dedupe_key` 查找已有事件（M12 重放去重，11.9）。"""
        session = self._session()
        try:
            rows = session.scalars(
                select(AgentEvent)
                .where(AgentEvent.run_id == run_id)
                .order_by(AgentEvent.sequence)
            ).all()
            for row in rows:
                payload = row.payload or {}
                if payload.get("dedupe_key") == dedupe_key:
                    return AgentEventEnvelope(
                        run_id=row.run_id,
                        sequence=row.sequence,
                        event_type=row.event_type,
                        created_at=row.created_at,
                        payload=payload,
                    )
            return None
        finally:
            session.close()


class JsonlEventMirror:
    """JSONL 镜像；失败不抛出（调用方会记录日志）。"""

    def __init__(self, settings: Settings | None = None, path: Path | None = None):
        self._settings = settings
        self._path = path
        self._lock = threading.Lock()

    def _target(self) -> Path:
        if self._path is not None:
            return self._path
        settings = self._settings or get_settings()
        settings.ensure_dirs()
        return settings.logs_dir / "agent_events.jsonl"

    def write(self, envelope: AgentEventEnvelope) -> None:
        line = envelope.model_dump(mode="json")
        with self._lock, open(self._target(), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(_sanitize(line), ensure_ascii=False) + "\n")


def _now() -> datetime:
    return datetime.now(UTC)


class EventEmitter:
    """单 Run 的事件发射器。

    `sequence` 分配与写入在同一把锁内完成，保证单进程内连续；
    多进程场景由 `(run_id, sequence)` 唯一约束兜底（冲突即报错，不静默重排）。
    `sink` 供 M10 Loop 观察事件（例如 SSE 队列），与持久化解耦。
    """

    def __init__(
        self,
        run_id: str,
        store: EventStore,
        *,
        mirror: JsonlEventMirror | None = None,
        sink: Callable[[AgentEventEnvelope], None] | None = None,
    ):
        if not run_id:
            raise EventError("INVALID_ARGUMENTS", "run_id 不能为空。")
        self.run_id = run_id
        self._store = store
        self._mirror = mirror
        self._sink = sink
        self._lock = threading.Lock()
        self._next = store.next_sequence(run_id)

    @property
    def next_sequence(self) -> int:
        return self._next

    def emit(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        dedupe_key: str | None = None,
    ) -> AgentEventEnvelope:
        if event_type not in EVENT_TYPES:
            raise EventError("INVALID_ARGUMENTS", f"未登记的事件类型：{event_type}")
        with self._lock:
            sanitized = _sanitize(payload or {})
            if dedupe_key is not None:
                sanitized["dedupe_key"] = dedupe_key
                finder = getattr(self._store, "find_by_dedupe_key", None)
                if callable(finder):
                    existing = finder(self.run_id, dedupe_key)
                    if existing is not None:
                        return existing
            sequence = self._next
            self._store.append(self.run_id, sequence, event_type, sanitized)
            self._next = sequence + 1
        envelope = AgentEventEnvelope(
            run_id=self.run_id,
            sequence=sequence,
            event_type=event_type,
            created_at=_now(),
            payload=sanitized,
        )
        if self._mirror is not None:
            try:
                self._mirror.write(envelope)
            except Exception:  # noqa: BLE001 - 镜像失败不影响 Run
                logger.warning("agent_events.jsonl 写入失败（不影响 Run）")
        if self._sink is not None:
            try:
                self._sink(envelope)
            except Exception:  # noqa: BLE001
                logger.exception("事件 sink 回调失败")
        return envelope


def event_sink_for(emitter: EventEmitter) -> Callable[[str, dict[str, Any]], AgentEventEnvelope]:
    """把 ToolRuntime 的 `(event_type, payload)` 回调接成事件发射器。"""

    def sink(event_type: str, payload: dict[str, Any]) -> AgentEventEnvelope:
        return emitter.emit(event_type, payload)

    return sink


def list_events(store: EventStore, run_id: str, after_sequence: int | None = None) -> list[AgentEventEnvelope]:
    """按 sequence 升序读取事件；`after_sequence` 用于 SSE 重连（M11 使用）。"""
    if not isinstance(store, SqliteEventStore):
        raise EventError("INVALID_ARGUMENTS", "list_events 仅支持 SqliteEventStore。")
    session = store._session()
    try:
        query = select(AgentEvent).where(AgentEvent.run_id == run_id)
        if after_sequence is not None:
            query = query.where(AgentEvent.sequence > after_sequence)
        rows = session.scalars(query.order_by(AgentEvent.sequence)).all()
        return [
            AgentEventEnvelope(
                run_id=row.run_id,
                sequence=row.sequence,
                event_type=row.event_type,
                created_at=row.created_at,
                payload=row.payload or {},
            )
            for row in rows
        ]
    finally:
        session.close()
