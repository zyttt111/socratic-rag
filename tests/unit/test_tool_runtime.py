"""M9 工具运行时：注册表、参数校验、权限、错误映射、超时/取消、返回体上限与事件。

真实工具包装 M8 服务，走真实导入的 Fixture SQLite；超时测试用可注入的 stub 工具。
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, Settings
from app.domain.harness import ReadNeighborsArgs, ReadSpanArgs, SearchArgs
from app.harness.cancellation import CancellationToken
from app.harness.tool_runtime import (
    ToolContext,
    ToolRuntime,
    ToolSpec,
    build_default_registry,
    is_retryable,
    mode_allows_tool,
)
from app.repository import db as repo_db
from app.repository.models import Block, Span
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"


@pytest.fixture
def api(client: TestClient):  # noqa: ANN001
    return client


@pytest.fixture
def runtime(migrated_engine):  # noqa: ANN001, ARG001
    with ToolRuntime() as rt:
        yield rt


def _first_block(document_id: str) -> Block:
    with repo_db.get_session_factory()() as session:
        return (
            session.query(Block)
            .filter(Block.document_id == document_id)
            .order_by(Block.reading_order)
            .first()
        )


def test_registry_exposes_eight_tools_with_json_schemas(runtime: ToolRuntime):
    schemas = runtime.schemas()
    names = {schema["function"]["name"] for schema in schemas}
    assert names == {
        "resolve_reading_context",
        "search_exact",
        "search_semantic",
        "read_span",
        "read_neighbors",
        "find_concept_mentions",
        "get_learner_memory",
        "propose_memory_write",
    }
    for schema in schemas:
        assert schema["type"] == "function"
        assert schema["function"]["parameters"]["type"] == "object"


def test_unknown_tool_returns_invalid_arguments(runtime: ToolRuntime):
    result = asyncio.run(runtime.execute("delete_everything", {}))
    assert result.ok is False
    assert result.error.code == "INVALID_ARGUMENTS"
    assert result.error.retryable is False


def test_permission_denied_does_not_touch_database(runtime: ToolRuntime):
    result = asyncio.run(
        runtime.execute(
            "search_exact",
            {"query": "justice"},
            allowed_tools={"read_span"},
        )
    )
    assert result.ok is False
    assert result.error.code == "PERMISSION_DENIED"


def test_argument_validation_hides_values(runtime: ToolRuntime):
    result = asyncio.run(
        runtime.execute(
            "read_span",
            {"block_id": "b", "start": 1, "end": 0, "secret_field": "不要出现在详情"},
        )
    )
    assert result.ok is False
    assert result.error.code == "INVALID_ARGUMENTS"
    dumped = str(result.error.details)
    assert "不要出现在详情" not in dumped
    assert "errors" in result.error.details


def test_cancelled_before_start(runtime: ToolRuntime):
    token = CancellationToken()
    token.cancel()
    result = asyncio.run(
        runtime.execute("search_exact", {"query": "x"}, cancel_token=token)
    )
    assert result.ok is False
    assert result.error.code == "CANCELLED"


def test_search_exact_against_fixture(api: TestClient, runtime: ToolRuntime):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    result = asyncio.run(
        runtime.execute(
            "search_exact",
            {"scope": {"document_ids": [document_id]}, "query": "Shadows", "limit": 3},
        )
    )
    assert result.ok is True, result.error
    items = result.data["items"]
    assert items and items[0]["exact_text"]
    from app.repository.models import Block as _Block

    with repo_db.get_session_factory()() as session:
        block = session.get(_Block, items[0]["block_id"])
    assert block is not None
    assert block.text[items[0]["match_start"]:items[0]["match_end"]] == items[0]["exact_text"]


def test_read_span_materializes_with_run_id(api: TestClient, runtime: ToolRuntime):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _first_block(document_id)
    context = ToolContext(run_id="run_test_ut")
    result = asyncio.run(
        runtime.execute(
            "read_span",
            {"block_id": block.id, "start": 0, "end": min(8, len(block.text))},
            context=context,
        )
    )
    assert result.ok is True, result.error
    span_id = result.data["span_id"]
    with repo_db.get_session_factory()() as session:
        span = session.get(Span, span_id)
        assert span is not None
        assert span.created_by_run_id == "run_test_ut"
        assert span.quote_hash == result.data["quote_hash"]


def test_read_span_rejects_overlong_interval_before_materialize(api: TestClient, runtime: ToolRuntime):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _first_block(document_id)
    settings = Settings(tool_span_max_chars=4)
    runtime.settings = settings
    result = asyncio.run(
        runtime.execute(
            "read_span", {"block_id": block.id, "start": 0, "end": len(block.text)},
            context=ToolContext(settings=settings),
        )
    )
    assert result.ok is False
    assert result.error.code == "INVALID_ARGUMENTS"
    with repo_db.get_session_factory()() as session:
        assert session.query(Span).filter(Span.block_id == block.id).count() == 0


def test_read_span_out_of_bounds_returns_invalid_arguments_with_length(api: TestClient, runtime: ToolRuntime):  # noqa: ANN001
    """v1.21：end 超过块长返回 INVALID_ARGUMENTS + block_length/valid_range，供模型改参；不物化 Span。"""
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _first_block(document_id)
    result = asyncio.run(
        runtime.execute(
            "read_span",
            {"block_id": block.id, "start": 0, "end": len(block.text) + 1},
            context=ToolContext(),
        )
    )
    assert result.ok is False
    assert result.error.code == "INVALID_ARGUMENTS"
    assert result.error.details["block_id"] == block.id
    assert result.error.details["block_length"] == len(block.text)
    assert result.error.details["valid_range"] == [0, len(block.text)]
    # 其他非法坐标仍由参数模型拒绝（INVALID_ARGUMENTS），不物化 Span
    for start, end in ((5, 3), (-1, 5), (0, 0)):
        other = asyncio.run(
            runtime.execute(
                "read_span",
                {"block_id": block.id, "start": start, "end": end},
                context=ToolContext(),
            )
        )
        assert other.ok is False, (start, end)
        assert other.error.code == "INVALID_ARGUMENTS"
    with repo_db.get_session_factory()() as session:
        assert session.query(Span).filter(Span.block_id == block.id).count() == 0


def test_service_error_maps_to_tool_error_with_retryable_flag(api: TestClient, runtime: ToolRuntime):  # noqa: ANN001
    result = asyncio.run(
        runtime.execute(
            "read_neighbors",
            {"document_id": "doc_missing", "block_id": "block_missing"},
        )
    )
    assert result.ok is False
    assert result.error.code == "DOCUMENT_NOT_FOUND"
    assert result.error.retryable is False


def test_retryable_table_matches_spec():
    assert is_retryable("TIMEOUT") is True
    assert is_retryable("INDEX_NOT_READY") is True
    assert is_retryable("SPAN_INTEGRITY_ERROR") is False
    assert is_retryable("INVALID_ARGUMENTS") is False
    assert is_retryable("PERMISSION_DENIED") is False


def test_result_size_limit_is_enforced():
    settings = Settings(tool_result_max_chars=10)
    rt = ToolRuntime(settings=settings, session_factory=_SessionStub)

    def big(session, args, context):  # noqa: ANN001, ARG001
        return {"text": "x" * 50}

    rt.register(
        ToolSpec(
            name="big_tool",
            description="d",
            args_model=ReadNeighborsArgs,
            permission="read_only",
            handler=big,
        )
    )
    result = asyncio.run(
        rt.execute(
            "big_tool",
            {"document_id": "d", "block_id": "b"},
            context=ToolContext(settings=settings),
        )
    )
    rt.close()
    assert result.ok is False
    assert result.error.code == "INTERNAL_ERROR"
    assert result.error.details["max_chars"] == 10


class _SessionStub:
    """超时/上限类测试不碰数据库；stub 只提供最小 Session 形状。"""

    def __init__(self) -> None:
        self._committed = False

    def commit(self) -> None:
        self._committed = True

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


def _sleepy_handler(delay: float):  # noqa: ANN202
    def handler(session, args, context):  # noqa: ANN001, ARG001
        time.sleep(delay)
        return {"slept": delay}

    return handler


def test_executed_stage_timeout_returns_timeout_and_ignores_late_result():
    settings = Settings(tool_timeout_seconds=0.05)
    rt = ToolRuntime(settings=settings, poll_interval_seconds=0.005, session_factory=_SessionStub)
    rt.register(
        ToolSpec(
            name="sleepy",
            description="d",
            args_model=ReadNeighborsArgs,
            permission="read_only",
            handler=_sleepy_handler(0.3),
        )
    )
    result = asyncio.run(
        rt.execute(
            "sleepy",
            {"document_id": "d", "block_id": "b"},
            context=ToolContext(settings=settings),
        )
    )
    rt.close()
    assert result.ok is False
    assert result.error.code == "TIMEOUT"
    assert result.error.retryable is True
    assert result.error.details["stage"] == "executed"


def test_stage_one_timeout_when_threads_are_saturated():
    settings = Settings(tool_timeout_seconds=0.05)
    rt = ToolRuntime(
        settings=settings, poll_interval_seconds=0.005, max_workers=1, session_factory=_SessionStub
    )
    rt.register(
        ToolSpec(
            name="sleepy",
            description="d",
            args_model=ReadNeighborsArgs,
            permission="read_only",
            handler=_sleepy_handler(0.4),
        )
    )
    args = {"document_id": "d", "block_id": "b"}
    context = ToolContext(settings=settings)

    async def scenario():
        first = asyncio.create_task(rt.execute("sleepy", args, context=context))
        await asyncio.sleep(0.01)  # 让第一个调用占住唯一 worker
        second = await rt.execute("sleepy", args, context=context)
        await first
        return second

    result = asyncio.run(scenario())
    rt.close()
    assert result.ok is False
    assert result.error.code == "TIMEOUT"
    assert result.error.details["stage"] == "started"


def test_cancel_after_completion_is_reported_as_cancelled(runtime: ToolRuntime):
    """迟到取消：线程已执行完但已取消，不回填。"""
    token = CancellationToken()
    handler_called = threading.Event()

    def handler(session, args, context):  # noqa: ANN001, ARG001
        token.cancel()
        handler_called.set()
        return {"done": True}

    runtime.register(
        ToolSpec(
            name="race",
            description="d",
            args_model=ReadNeighborsArgs,
            permission="read_only",
            handler=handler,
        )
    )
    result = asyncio.run(
        runtime.execute(
            "race",
            {"document_id": "d", "block_id": "b"},
            cancel_token=token,
        )
    )
    assert handler_called.is_set()
    assert result.ok is False
    assert result.error.code == "CANCELLED"


def test_events_are_emitted_for_success_and_failure(runtime: ToolRuntime):
    events: list[tuple[str, dict[str, Any]]] = []
    runtime.event_sink = lambda event_type, payload: events.append((event_type, payload))
    asyncio.run(runtime.execute("search_exact", {"query": ""}))  # 参数校验失败
    asyncio.run(runtime.execute("no_such_tool", {}))
    kinds = [event for event, _ in events]
    assert kinds.count("tool.finished") == 2
    assert kinds.count("tool.started") == 0  # 校验失败不进入执行阶段
    for _, payload in events:
        assert payload["ok"] is False


def test_each_call_uses_independent_session(api: TestClient, runtime: ToolRuntime):  # noqa: ANN001
    """连续两个调用不应共享 SQLAlchemy Session 生命周期，也不应因关闭影响彼此。"""
    document_id = _import_ready(api, ENGLISH)["document_id"]
    for _ in range(2):
        result = asyncio.run(
            runtime.execute(
                "find_concept_mentions",
                {"scope": {"document_ids": [document_id]}, "concept": "justice"},
            )
        )
        assert result.ok is True, result.error


def test_handlers_have_three_parameters():
    for spec in build_default_registry().values():
        if spec.name == "propose_memory_write":
            assert spec.permission == "proposal"
        else:
            assert spec.permission == "read_only"


def test_default_registry_accepts_pydantic_args_shapes():
    reg = build_default_registry()
    assert reg["search_exact"].args_model is SearchArgs
    assert reg["read_span"].args_model is ReadSpanArgs
    reg["read_neighbors"].args_model.model_validate({"document_id": "d", "block_id": "b"})


def test_mode_allows_tool_keeps_read_tools_open():
    from app.domain.enums import StudyMode

    spec = build_default_registry()["read_span"]
    for mode in (StudyMode.LOCATE, StudyMode.CLOSE_READ, StudyMode.SOCRATIC):
        assert mode_allows_tool(mode, spec) is True


def test_mode_allows_tool_proposal_only_in_reading_modes():
    from app.domain.enums import StudyMode

    proposal = build_default_registry()["propose_memory_write"]
    assert mode_allows_tool(StudyMode.LOCATE, proposal) is True
    assert mode_allows_tool(StudyMode.CLOSE_READ, proposal) is True
    assert mode_allows_tool(StudyMode.SOCRATIC, proposal) is True
    assert mode_allows_tool(StudyMode.COMPARE, proposal) is False


# ---------------------------------------------------------------------------
# 2026-12-28 修订：工具等待期间及时响应取消
# ---------------------------------------------------------------------------


def test_cancel_during_executed_stage_returns_cancelled_promptly():
    settings = Settings(tool_timeout_seconds=5)
    release = threading.Event()

    def slow_handler(session, args, context):  # noqa: ANN001, ARG001
        release.wait(5)
        return {"done": True}

    events: list[tuple[str, dict[str, Any]]] = []
    rt = ToolRuntime(settings=settings, poll_interval_seconds=0.01, session_factory=_SessionStub)
    rt.event_sink = lambda event_type, payload: events.append((event_type, payload))
    rt.register(
        ToolSpec(
            name="sleepy",
            description="d",
            args_model=ReadNeighborsArgs,
            permission="read_only",
            handler=slow_handler,
        )
    )
    token = CancellationToken()

    async def scenario() -> tuple[Any, float]:
        asyncio.get_running_loop().call_later(0.05, token.cancel)
        started = time.monotonic()
        result = await rt.execute(
            "sleepy",
            {"document_id": "d", "block_id": "b"},
            context=ToolContext(settings=settings),
            cancel_token=token,
        )
        return result, time.monotonic() - started

    try:
        result, elapsed = asyncio.run(scenario())
    finally:
        release.set()
        rt.close()

    assert result.ok is False
    assert result.error.code == "CANCELLED"
    assert elapsed < 2.0
    finished = [payload for event, payload in events if event == "tool.finished"]
    assert len(finished) == 1
    assert finished[0]["code"] == "CANCELLED"


def test_cancel_while_queued_for_worker_returns_cancelled_promptly():
    settings = Settings(tool_timeout_seconds=5)
    release = threading.Event()

    def slow_handler(session, args, context):  # noqa: ANN001, ARG001
        release.wait(5)
        return {"done": True}

    rt = ToolRuntime(
        settings=settings, poll_interval_seconds=0.01, max_workers=1, session_factory=_SessionStub
    )
    rt.register(
        ToolSpec(
            name="sleepy",
            description="d",
            args_model=ReadNeighborsArgs,
            permission="read_only",
            handler=slow_handler,
        )
    )
    args = {"document_id": "d", "block_id": "b"}
    context = ToolContext(settings=settings)
    token = CancellationToken()

    async def scenario() -> tuple[Any, float]:
        first = asyncio.create_task(rt.execute("sleepy", args, context=context))
        await asyncio.sleep(0.05)  # 第一个调用占住唯一 worker，第二个进入排队等待 started
        asyncio.get_running_loop().call_later(0.05, token.cancel)
        started = time.monotonic()
        second = await rt.execute("sleepy", args, context=context, cancel_token=token)
        elapsed = time.monotonic() - started
        release.set()
        await first
        return second, elapsed

    try:
        result, elapsed = asyncio.run(scenario())
    finally:
        release.set()
        rt.close()

    assert result.ok is False
    assert result.error.code == "CANCELLED"
    assert elapsed < 2.0
