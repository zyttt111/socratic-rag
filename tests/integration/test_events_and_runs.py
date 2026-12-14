"""M9 事件与会话/Run 状态机（spec 8.7、9.7、16.1）。

SQLite 是事实源；JSONL 是脱敏镜像。事件序号连续、只追加；Run 终态不可重入。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, Settings
from app.domain.enums import RunStatus, StudyMode
from app.domain.models import BookScope, ReadingAnchor
from app.harness.events import (
    EVENT_TYPES,
    EventEmitter,
    EventError,
    JsonlEventMirror,
    SqliteEventStore,
    list_events,
)
from app.logging import configure_logging, reset_logging_for_tests
from app.repository import db as repo_db
from app.repository import study as study_repo
from app.repository.models import Block, Document, Edition, Section
from app.services.errors import ServiceError
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001, ARG001
    return client


def _anchor_for(document_id: str) -> ReadingAnchor:
    with repo_db.get_session_factory()() as session:
        document: Document = session.get(Document, document_id)
        block = (
            session.query(Block)
            .filter(Block.document_id == document_id)
            .order_by(Block.reading_order)
            .first()
        )
        edition: Edition = session.get(Edition, document.edition_id)
        section = session.get(Section, block.section_id) if block.section_id else None
        return ReadingAnchor(
            work_id=edition.work_id,
            edition_id=edition.id,
            document_id=document.id,
            section_id=section.id if section else "",
            block_id=block.id,
        )


def test_create_session_persists_anchor_and_scope(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    scope = BookScope(document_ids=[document_id])
    with repo_db.get_session_factory()() as session:
        row = study_repo.create_session(
            session, anchor=anchor, scope=scope, mode=StudyMode.CLOSE_READ.value
        )
        session.commit()
        loaded = study_repo.get_session(session, row.id)
        assert loaded is not None
        assert loaded.user_anchor["block_id"] == anchor.block_id
        assert loaded.scope_json["document_ids"] == [document_id]
        assert loaded.mode == "close_read"


def test_run_state_machine_happy_path_and_terminal_lock(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    with repo_db.get_session_factory()() as session:
        s = study_repo.create_session(
            session,
            anchor=_anchor_for(document_id),
            scope=BookScope(document_ids=[document_id]),
            mode=StudyMode.LOCATE.value,
        )
        run = study_repo.create_run(session, session_id=s.id, model_name="fake-model")
        session.commit()

        run = study_repo.transition_run(session, run, RunStatus.RUNNING)
        assert run.started_at is not None
        run = study_repo.transition_run(
            session, run, RunStatus.COMPLETED, final_payload={"status": "answered"}
        )
        session.commit()
        assert run.status == "completed"
        assert run.ended_at is not None
        assert run.final_payload == {"status": "answered"}

        with pytest.raises(ServiceError) as excinfo:
            study_repo.transition_run(session, run, RunStatus.RUNNING)
        assert excinfo.value.status_code == 409


def test_run_failure_requires_spec_error_code(api: TestClient):  # noqa: ANN001
    with repo_db.get_session_factory()() as session:
        s = study_repo.create_session(
            session,
            anchor=None,
            scope=BookScope(),
            mode=StudyMode.COMPARE.value,
        )
        run = study_repo.create_run(session, session_id=s.id, model_name="fake")
        run = study_repo.transition_run(session, run, RunStatus.RUNNING)
        with pytest.raises(ServiceError) as excinfo:
            study_repo.transition_run(
                session, run, RunStatus.FAILED, error_code="Traceback: secret leak"
            )
        assert excinfo.value.status_code == 422
        study_repo.transition_run(session, run, RunStatus.FAILED, error_code="TIMEOUT")
        session.commit()
        assert run.error_code == "TIMEOUT"


def test_pending_run_can_be_cancelled_before_execution(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    with repo_db.get_session_factory()() as session:
        s = study_repo.create_session(
            session, anchor=_anchor_for(document_id), scope=BookScope(), mode="locate"
        )
        run = study_repo.create_run(session, session_id=s.id, model_name="fake")
        study_repo.transition_run(session, run, RunStatus.CANCELLED)
        session.commit()
        assert run.status == "cancelled"
        assert run.started_at is None


def test_unknown_session_rejects_run_creation(migrated_engine):  # noqa: ANN001, ARG001
    with repo_db.get_session_factory()() as session:
        with pytest.raises(ServiceError) as excinfo:
            study_repo.create_run(session, session_id="session_missing", model_name="fake")
        assert excinfo.value.code == "INVALID_ARGUMENTS"


def test_event_sequence_is_continuous_and_listable(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    with repo_db.get_session_factory()() as session:
        s = study_repo.create_session(
            session, anchor=_anchor_for(document_id), scope=BookScope(), mode="locate"
        )
        run = study_repo.create_run(session, session_id=s.id, model_name="fake")
        session.commit()
        run_id = run.id

    store = SqliteEventStore(repo_db.get_session_factory())
    emitter = EventEmitter(run_id, store)
    envelopes = [
        emitter.emit("run.started", {}),
        emitter.emit("model.started", {"step": 0}),
        emitter.emit("tool.finished", {"name": "search_exact", "ok": True}),
    ]
    assert [envelope.sequence for envelope in envelopes] == [0, 1, 2]

    events = list_events(store, run_id)
    assert [event.sequence for event in events] == [0, 1, 2]
    assert list_events(store, run_id, after_sequence=1)[0].sequence == 2
    with repo_db.get_session_factory()() as session:
        assert len(study_repo.events_for_run(session, run_id)) == 3


def _create_run_row(session_id: str, run_id: str) -> None:
    """事件表对 study_runs 有外键；测试直接建一行最小 Run。"""
    with repo_db.get_session_factory()() as session:
        s = study_repo.create_session(
            session, anchor=None, scope=BookScope(), mode="compare", session_id=session_id
        )
        run = study_repo.create_run(
            session, session_id=s.id, model_name="fake", run_id=run_id
        )
        session.commit()
        assert run.id == run_id


def test_event_type_must_be_registered(migrated_engine):  # noqa: ANN001, ARG001
    _create_run_row("session_x_evt", "run_x")
    store = SqliteEventStore(repo_db.get_session_factory())
    with pytest.raises(EventError) as excinfo:
        store.append("run_x", 0, "made.up.event", {})
    assert excinfo.value.code == "INTERNAL_ERROR"
    emitter = EventEmitter("run_x", SqliteEventStore(repo_db.get_session_factory()))
    with pytest.raises(EventError) as excinfo:
        emitter.emit("made.up.event", {})
    assert excinfo.value.code == "INVALID_ARGUMENTS"
    assert "answer.ready" in EVENT_TYPES


def test_events_survive_run_failure(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    with repo_db.get_session_factory()() as session:
        s = study_repo.create_session(
            session, anchor=_anchor_for(document_id), scope=BookScope(), mode="locate"
        )
        run = study_repo.create_run(session, session_id=s.id, model_name="fake")
        session.commit()
        run_id = run.id
    emitter = EventEmitter(run_id, SqliteEventStore(repo_db.get_session_factory()))
    emitter.emit("run.started", {})
    emitter.emit("tool.finished", {"name": "read_span", "code": "TIMEOUT", "retryable": True})
    with repo_db.get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        study_repo.transition_run(session, run, RunStatus.RUNNING)
        study_repo.transition_run(session, run, RunStatus.FAILED, error_code="TIMEOUT")
        session.commit()
    events = list_events(SqliteEventStore(repo_db.get_session_factory()), run_id)
    assert len(events) == 2


def test_jsonl_mirror_redacts_secrets(tmp_data_dir, migrated_engine):  # noqa: ANN001, ARG001
    settings = Settings(
        app_data_dir=tmp_data_dir,
        model_provider="openai",
        model_name="m",
        model_api_key="sk-events-secret-987654321",
    )
    configure_logging(settings, console=False)
    try:
        _create_run_row("session_redact", "run_redact")
        store = SqliteEventStore(repo_db.get_session_factory())
        mirror = JsonlEventMirror(settings)
        emitter = EventEmitter("run_redact", store, mirror=mirror)
        emitter.emit("run.started", {"note": "sk-events-secret-987654321"})
        # SQLite 事实源同样脱敏。
        rows = list_events(store, "run_redact")
        assert "sk-events-secret-987654321" not in json.dumps(rows[0].payload, ensure_ascii=False)
        path = settings.logs_dir / "agent_events.jsonl"
        content = path.read_text(encoding="utf-8")
        assert "sk-events-secret-987654321" not in content
        assert "[REDACTED]" in content
        envelope = json.loads(content.splitlines()[0])
        assert envelope["run_id"] == "run_redact"
        assert envelope["sequence"] == 0
    finally:
        reset_logging_for_tests()


def test_jsonl_mirror_failure_does_not_break_run(tmp_path, migrated_engine):  # noqa: ANN001, ARG001
    """镜像路径不可写时，事件仍写入 SQLite（spec 8.7）。"""
    _create_run_row("session_mirror_fail", "run_mirror_fail")
    store = SqliteEventStore(repo_db.get_session_factory())
    mirror = JsonlEventMirror(path=tmp_path / "missing" / "dir" / "events.jsonl")
    emitter = EventEmitter("run_mirror_fail", store, mirror=mirror)
    envelope = emitter.emit("run.started", {"ok": True})
    assert envelope.sequence == 0
    assert list_events(store, "run_mirror_fail")[0].payload == {"ok": True}


def test_tool_runtime_event_sink_writes_agent_events(api: TestClient):  # noqa: ANN001
    """ToolRuntime 的 (event_type, payload) 回调可以直接接事件发射器。"""
    import asyncio

    from app.harness.events import event_sink_for
    from app.harness.tool_runtime import ToolRuntime

    document_id = _import_ready(api, ENGLISH)["document_id"]
    run_id = "run_tool_events"
    _create_run_row("session_tool_events", run_id)
    emitter = EventEmitter(run_id, SqliteEventStore(repo_db.get_session_factory()))
    with ToolRuntime(event_sink=event_sink_for(emitter)) as runtime:
        asyncio.run(
            runtime.execute(
                "search_exact",
                {"scope": {"document_ids": [document_id]}, "query": "Shadows"},
            )
        )
    events = list_events(SqliteEventStore(repo_db.get_session_factory()), run_id)
    types = [event.event_type for event in events]
    assert types == ["tool.started", "tool.finished"]
    assert events[1].payload["ok"] is True
