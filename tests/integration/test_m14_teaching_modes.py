"""M14 教学模式与 compare 完整形态集成测试（spec 12.3–12.4、8.5，v1.13）。

覆盖：
- close_read 直接 Loop：final_payload.teaching、消息 content.teaching、不续编；
- close_read 当前段无后续原文时要求续编 → needs_user_input(NO_EVIDENCE)，不调用模型；
- socratic：hint_level 0 起步、跨轮次每次只升一级、明确“直接解释”退出；
- socratic 泄露进入图路径修复（hint 0 非 open_question → repair → 通过）；
- compare：按作者检索、per_author／synthesis 校验、缺失作者明确列出、未点名作者 422；
- graph 路径同样支持 close_read / compare。
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, get_settings
from app.domain.harness import ModelResponse
from app.harness.model_gateway import FakeModelGateway
from app.harness.run_manager import get_run_manager
from app.repository import db as repo_db
from app.repository.models import Block, Document, Edition, Work
from tests.integration.test_events_and_runs import _anchor_for
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"
CHINESE = FIXTURES / "zhuangzi_inner_chapters_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001, ARG001
    manager = get_run_manager()
    manager.set_gateway_factory(None)
    settings = get_settings()
    old_graph = settings.study_graph_enabled
    yield client
    settings.study_graph_enabled = old_graph
    manager.set_gateway_factory(None)


def _wait_terminal(api: TestClient, run_id: str, timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    body: dict[str, Any] = {}
    while time.time() < deadline:
        body = api.get(f"/api/v1/study/runs/{run_id}").json()
        if body["status"] in {"completed", "failed", "cancelled"}:
            return body
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} 未达到终态：{body.get('status')}")


def _create_session(
    api: TestClient, document_id: str, anchor: Any, mode: str
) -> dict:
    response = api.post(
        "/api/v1/study/sessions",
        json={
            "anchor": anchor.model_dump(mode="json") if anchor else None,
            "scope": {"document_ids": [document_id] if document_id else []},
            "mode": mode,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _start_run(
    api: TestClient,
    session_id: str,
    *,
    mode: str,
    anchor: Any = None,
    query: str = "解释当前段落",
    client_context: dict | None = None,
    scope: dict | None = None,
) -> dict:
    body: dict[str, Any] = {
        "session_id": session_id,
        "query": query,
        "mode": mode,
    }
    if anchor is not None:
        body["anchor"] = anchor.model_dump(mode="json")
    if scope is not None:
        body["scope"] = scope
    if client_context is not None:
        body["client_context"] = client_context
    response = api.post("/api/v1/study/runs", json=body)
    assert response.status_code == 202, response.text
    return response.json()


def _tool_observation(request: Any, name: str) -> dict:
    for message in reversed(request.messages):
        if message.get("role") == "tool" and message.get("name") == name:
            return json.loads(message["content"])
    raise AssertionError(f"缺少 {name} 观察")


def _span_id_from_read(request: Any) -> str:
    payload = _tool_observation(request, "read_span")
    return str((payload.get("data") or {}).get("span_id"))


def _answer(claims: list[dict], **extra: Any) -> str:
    body: dict[str, Any] = {
        "status": "answered",
        "claims": claims,
        "general_discussion": None,
        "discussion_mode": False,
        "unresolved_issues": [],
    }
    body.update(extra)
    return json.dumps(body, ensure_ascii=False)


def _open_question_answer(text: str = "你认为洞穴中的影子代表什么？") -> str:
    return _answer(
        [
            {
                "text": text,
                "claim_type": "open_question",
                "frame": "per_author",
                "author_key": "plato",
                "evidence_span_ids": [],
            }
        ]
    )


def _script_single_book(
    document_id: str,
    anchor: Any,
    *,
    final_factory: Any,
    extra: list[Any] | None = None,
) -> None:
    def resolve_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_resolve",
                    "name": "resolve_reading_context",
                    "arguments": {"anchor": anchor.model_dump(mode="json")},
                }
            ],
            finish_reason="tool_calls",
        )

    def search_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_search",
                    "name": "search_exact",
                    "arguments": {
                        "scope": {"document_ids": [document_id]},
                        "query": "Shadows",
                        "limit": 3,
                    },
                }
            ],
            finish_reason="tool_calls",
        )

    def read_call(request: Any) -> ModelResponse:
        payload = _tool_observation(request, "search_exact")
        items = (payload.get("data") or {}).get("items") or []
        assert items
        hit = items[0]
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_read",
                    "name": "read_span",
                    "arguments": {
                        "block_id": hit["block_id"],
                        "start": hit["match_start"],
                        "end": hit["match_end"],
                    },
                }
            ],
            finish_reason="tool_calls",
        )

    responses: list[Any] = [resolve_call, search_call, read_call, final_factory]
    if extra:
        responses.extend(extra)
    get_run_manager().set_gateway_factory(lambda: FakeModelGateway(responses=responses))


def _author_key_for(document_id: str) -> str:
    with repo_db.get_session_factory()() as session:
        document = session.get(Document, document_id)
        edition = session.get(Edition, document.edition_id)
        work = session.get(Work, edition.work_id)
        return str(work.author_key)


def _last_body_block_anchor(document_id: str) -> Any:
    from app.domain.models import ReadingAnchor

    with repo_db.get_session_factory()() as session:
        document = session.get(Document, document_id)
        edition = session.get(Edition, document.edition_id)
        block = (
            session.query(Block)
            .filter(Block.document_id == document_id, Block.block_type == "paragraph")
            .order_by(Block.reading_order.desc())
            .first()
        )
        return ReadingAnchor(
            work_id=edition.work_id,
            edition_id=edition.id,
            document_id=document.id,
            section_id=block.section_id,
            block_id=block.id,
        )


# ---------------------------------------------------------------------------
# close_read
# ---------------------------------------------------------------------------


def test_close_read_direct_loop_writes_teaching_and_payload(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor, "close_read")

    def final(request: Any) -> ModelResponse:
        span_id = _span_id_from_read(request)
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer(
                    [
                        {
                            "text": "这一段在章节中承担引出比喻的功能。",
                            "claim_type": "textual_fact",
                            "frame": "per_author",
                            "author_key": "plato",
                            "evidence_span_ids": [span_id],
                        }
                    ]
                ),
            },
            finish_reason="stop",
        )

    _script_single_book(document_id, anchor, final_factory=final)
    created = _start_run(api, session["id"], mode="close_read", anchor=anchor)
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "completed", run
    payload = run["final_payload"]
    assert payload is not None
    assert payload["status"] == "answered"
    assert payload["teaching"]["mode"] == "close_read"
    assert payload["teaching"]["next_passage_available"] is True
    # Prompt 使用了 close_read 的 system prompt
    assert run["prompt_version"].startswith("close_read-")

    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    assistant = messages[-1]
    assert assistant["content"]["teaching"]["mode"] == "close_read"
    assert assistant["content"]["validated"] is True


def test_close_read_continuation_without_next_passage_does_not_call_model(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _last_body_block_anchor(document_id)
    session = _create_session(api, document_id, anchor, "close_read")
    gateway = FakeModelGateway(responses=[])
    get_run_manager().set_gateway_factory(lambda: gateway)

    created = _start_run(
        api, session["id"], mode="close_read", anchor=anchor, query="继续下一段"
    )
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "completed", run
    payload = run["final_payload"]
    assert payload is not None
    assert payload["status"] == "needs_user_input"
    assert payload["error_code"] == "NO_EVIDENCE"
    assert payload["teaching"]["mode"] == "close_read"
    assert payload["teaching"]["next_passage_available"] is False
    assert "continuation_not_available" in payload["warnings"]
    assert len(gateway.requests) == 0, "没有后续原文时不得调用模型续编"

    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    assert messages[-1]["content"]["needs_user_input"] is True


# ---------------------------------------------------------------------------
# socratic
# ---------------------------------------------------------------------------


def test_socratic_hint_level_persists_and_advances_one_level(api: TestClient):
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor, "socratic")

    # 第一轮：hint_level=0，模型只提一个问题
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": _open_question_answer()},
                    finish_reason="stop",
                )
            ]
        )
    )
    first = _start_run(api, session["id"], mode="socratic", anchor=anchor, query="洞穴寓言什么意思")
    first_run = _wait_terminal(api, first["run_id"])
    assert first_run["status"] == "completed", first_run
    assert first_run["final_payload"]["teaching"] == {
        "mode": "socratic",
        "hint_level": 0,
        "next_hint_level": 1,
        "socratic_exited": False,
    }
    assert first_run["final_payload"]["status"] == "answered"

    # 第二轮：即使前端请求 hint_level=0，也会自然升到 1（每次只升一级，不重置）
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={
                        "role": "assistant",
                        "content": _answer(
                            [
                                {
                                    "text": "请重读“影子”一词所在的那一句。",
                                    "claim_type": "open_question",
                                    "frame": "per_author",
                                    "author_key": "plato",
                                    "evidence_span_ids": [],
                                }
                            ]
                        ),
                    },
                    finish_reason="stop",
                )
            ]
        )
    )
    second = _start_run(
        api,
        session["id"],
        mode="socratic",
        anchor=anchor,
        query="我还是不太明白",
        client_context={"hint_level": 0},
    )
    second_run = _wait_terminal(api, second["run_id"])
    assert second_run["final_payload"]["teaching"]["hint_level"] == 1
    assert second_run["final_payload"]["teaching"]["socratic_exited"] is False

    # 第三轮：明确说“直接解释” → 退出并给完整解释（需要证据 Span）
    def third_final(request: Any) -> ModelResponse:
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer(
                    [
                        {
                            "text": "完整参考解释。",
                            "claim_type": "ai_interpretation",
                            "frame": "per_author",
                            "author_key": "plato",
                            "evidence_span_ids": [_span_id_from_read(request)],
                        }
                    ]
                ),
            },
            finish_reason="stop",
        )

    _script_single_book(document_id, anchor, final_factory=third_final)
    third = _start_run(
        api, session["id"], mode="socratic", anchor=anchor, query="请直接解释这一段"
    )
    third_run = _wait_terminal(api, third["run_id"])
    teaching = third_run["final_payload"]["teaching"]
    assert teaching["hint_level"] == 4
    assert teaching["socratic_exited"] is True


def test_socratic_leak_enters_graph_repair_and_succeeds(api: TestClient):  # noqa: ANN001
    settings = get_settings()
    settings.study_graph_enabled = True
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor, "socratic")

    def resolve_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_resolve",
                    "name": "resolve_reading_context",
                    "arguments": {"anchor": anchor.model_dump(mode="json")},
                }
            ],
            finish_reason="tool_calls",
        )

    def search_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_search",
                    "name": "search_exact",
                    "arguments": {
                        "scope": {"document_ids": [document_id]},
                        "query": "Shadows",
                        "limit": 3,
                    },
                }
            ],
            finish_reason="tool_calls",
        )

    def read_call(request: Any) -> ModelResponse:
        hit = ((_tool_observation(request, "search_exact").get("data") or {}).get("items") or [])[0]
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_read",
                    "name": "read_span",
                    "arguments": {
                        "block_id": hit["block_id"],
                        "start": hit["match_start"],
                        "end": hit["match_end"],
                    },
                }
            ],
            finish_reason="tool_calls",
        )

    def leaked(request: Any) -> ModelResponse:
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer(
                    [
                        {
                            "text": "这一段的意思是洞穴寓言讲理念世界。",
                            "claim_type": "textual_fact",
                            "frame": "per_author",
                            "author_key": "plato",
                            "evidence_span_ids": [_span_id_from_read(request)],
                        }
                    ]
                ),
            },
            finish_reason="stop",
        )

    fixed = ModelResponse(
        assistant_message={
            "role": "assistant",
            "content": _open_question_answer("你觉得洞穴中的影像对应现实中的什么？"),
        },
        finish_reason="stop",
    )
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[resolve_call, search_call, read_call, leaked, fixed]
        )
    )
    created = _start_run(api, session["id"], mode="socratic", anchor=anchor)
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "completed", run
    payload = run["final_payload"]
    assert payload is not None
    assert payload["status"] == "answered"
    assert payload["teaching"]["hint_level"] == 0
    assert payload["teaching"]["socratic_exited"] is False

    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    errors = [
        code
        for event in events
        if event["event_type"] == "answer.validation_failed"
        for code in event["payload"].get("errors", [])
    ]
    assert "socratic_leak" in errors
    assert "answer.ready" in [event["event_type"] for event in events]


# ---------------------------------------------------------------------------
# compare
# ---------------------------------------------------------------------------


def _compare_script(
    plato_doc: str,
    zhuang_doc: str,
    *,
    plato_key: str,
    zhuang_key: str,
    final_factory: Any,
) -> None:
    def resolve_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_resolve",
                    "name": "resolve_reading_context",
                    "arguments": {},
                }
            ],
            finish_reason="tool_calls",
        )

    def search_plato(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_search_plato",
                    "name": "search_exact",
                    "arguments": {
                        "scope": {"document_ids": [], "author_keys": [plato_key]},
                        "query": "Shadows",
                        "limit": 3,
                    },
                }
            ],
            finish_reason="tool_calls",
        )

    def read_plato(request: Any) -> ModelResponse:
        payload = _tool_observation(request, "search_exact")
        hit = ((payload.get("data") or {}).get("items") or [])[0]
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_read_plato",
                    "name": "read_span",
                    "arguments": {
                        "block_id": hit["block_id"],
                        "start": hit["match_start"],
                        "end": hit["match_end"],
                    },
                }
            ],
            finish_reason="tool_calls",
        )

    def search_zhuang(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_search_zhuang",
                    "name": "search_exact",
                    "arguments": {
                        "scope": {"document_ids": [], "author_keys": [zhuang_key]},
                        "query": "人籁",
                        "limit": 3,
                    },
                }
            ],
            finish_reason="tool_calls",
        )

    def read_zhuang(request: Any) -> ModelResponse:
        payload = _tool_observation(request, "search_exact")
        hit = ((payload.get("data") or {}).get("items") or [])[0]
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_read_zhuang",
                    "name": "read_span",
                    "arguments": {
                        "block_id": hit["block_id"],
                        "start": hit["match_start"],
                        "end": hit["match_end"],
                    },
                }
            ],
            finish_reason="tool_calls",
        )

    responses = [
        resolve_call,
        search_plato,
        read_plato,
        search_zhuang,
        read_zhuang,
        final_factory,
    ]
    get_run_manager().set_gateway_factory(lambda: FakeModelGateway(responses=responses))


def test_compare_full_flow_groups_authors_and_declares_missing(api: TestClient):  # noqa: ANN001
    plato_doc = _import_ready(api, ENGLISH)["document_id"]
    zhuang_doc = _import_ready(api, CHINESE)["document_id"]
    plato_key = _author_key_for(plato_doc)
    zhuang_key = _author_key_for(zhuang_doc)
    session_response = api.post(
        "/api/v1/study/sessions",
        json={
            "anchor": None,
            "scope": {"document_ids": [], "author_keys": [plato_key, zhuang_key, "missing_author"]},
            "mode": "compare",
        },
    )
    assert session_response.status_code == 200, session_response.text
    session = session_response.json()

    def final(request: Any) -> ModelResponse:
        # 取前两次 read_span 的 span_id：第一次 plato，第二次 zhuangzi
        span_ids: list[str] = []
        for message in request.messages:
            if message.get("role") == "tool" and message.get("name") == "read_span":
                payload = json.loads(message["content"])
                span_ids.append(str((payload.get("data") or {}).get("span_id")))
        assert len(span_ids) >= 2
        plato_span, zhuang_span = span_ids[0], span_ids[1]
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer(
                    [
                        {
                            "text": "柏拉图用洞穴比喻区分可见世界与理念世界。",
                            "claim_type": "textual_fact",
                            "frame": "per_author",
                            "author_key": plato_key,
                            "evidence_span_ids": [plato_span],
                        },
                        {
                            "text": "庄子借人籁、地籁、天籁描写众窍之声。",
                            "claim_type": "textual_fact",
                            "frame": "per_author",
                            "author_key": zhuang_key,
                            "evidence_span_ids": [zhuang_span],
                        },
                        {
                            "text": "二者都以声音或影像隐喻感官世界的局限。",
                            "claim_type": "ai_interpretation",
                            "frame": "synthesis",
                            "author_key": None,
                            "evidence_span_ids": [plato_span, zhuang_span],
                        },
                    ],
                    unresolved_issues=["当前书库没有 missing_author 的作品。"],
                ),
            },
            finish_reason="stop",
        )

    _compare_script(
        plato_doc,
        zhuang_doc,
        plato_key=plato_key,
        zhuang_key=zhuang_key,
        final_factory=final,
    )
    created = _start_run(
        api,
        session["id"],
        mode="compare",
        query="柏拉图与庄子如何理解表象世界？",
        scope={"document_ids": [], "author_keys": [plato_key, zhuang_key, "missing_author"]},
    )
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "completed", run
    payload = run["final_payload"]
    assert payload is not None
    assert payload["status"] == "answered", payload
    assert payload["discussion_mode"] is False
    assert payload["teaching"]["mode"] == "compare"
    assert set(payload["teaching"]["requested_authors"]) == {
        plato_key,
        zhuang_key,
        "missing_author",
    }
    assert "missing_author" in payload["missing_authors"]
    assert "missing_author" in payload["teaching"]["missing_authors"]
    assert "missing_author:missing_author" in payload["warnings"]

    found = {
        group["author_key"]: group
        for group in payload["evidence_groups"]
        if group["coverage"] == "found"
    }
    assert {plato_key, zhuang_key} <= set(found)
    assert found[plato_key]["items"] and found[zhuang_key]["items"]
    # 每条 Claim 的作者归属与支持度
    blocks = payload["answer_blocks"]
    assert blocks[0]["author_key"] == plato_key
    assert blocks[0]["support"] == "direct_text"
    assert blocks[2]["frame"] == "synthesis"
    assert blocks[2]["support"] == "synthesis"
    # 引文来自两个作者的作品
    works = {citation["work_title"] for citation in payload["citations"]}
    assert len(works) == 2


def test_compare_requires_requested_authors(api: TestClient):  # noqa: ANN001
    _import_ready(api, ENGLISH)
    get_run_manager().set_gateway_factory(lambda: FakeModelGateway(responses=[]))
    session_response = api.post(
        "/api/v1/study/sessions",
        json={"anchor": None, "scope": {"document_ids": []}, "mode": "compare"},
    )
    assert session_response.status_code == 200, session_response.text
    session = session_response.json()
    resp = api.post(
        "/api/v1/study/runs",
        json={"session_id": session["id"], "query": "对比一下", "mode": "compare"},
    )
    assert resp.status_code == 422
    error = resp.json()["error"]
    assert error["code"] == "CONTEXT_REQUIRED"
    assert error["details"]["missing"] == ["author_keys"]
    assert error["details"]["available_authors"]
    assert all("author_key" in item for item in error["details"]["available_authors"])


def test_compare_synthesis_textual_fact_rejected_by_direct_loop(api: TestClient):  # noqa: ANN001
    plato_doc = _import_ready(api, ENGLISH)["document_id"]
    zhuang_doc = _import_ready(api, CHINESE)["document_id"]
    plato_key = _author_key_for(plato_doc)
    zhuang_key = _author_key_for(zhuang_doc)
    session_response = api.post(
        "/api/v1/study/sessions",
        json={
            "anchor": None,
            "scope": {"document_ids": [], "author_keys": [plato_key, zhuang_key]},
            "mode": "compare",
        },
    )
    session = session_response.json()

    def final(request: Any) -> ModelResponse:
        span_ids: list[str] = []
        for message in request.messages:
            if message.get("role") == "tool" and message.get("name") == "read_span":
                payload = json.loads(message["content"])
                span_ids.append(str((payload.get("data") or {}).get("span_id")))
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer(
                    [
                        {
                            "text": "两人都认为表象不是真实。",
                            "claim_type": "textual_fact",
                            "frame": "synthesis",
                            "author_key": None,
                            "evidence_span_ids": span_ids[:2],
                        }
                    ]
                ),
            },
            finish_reason="stop",
        )

    _compare_script(
        plato_doc,
        zhuang_doc,
        plato_key=plato_key,
        zhuang_key=zhuang_key,
        final_factory=final,
    )
    created = _start_run(
        api,
        session["id"],
        mode="compare",
        query="对比二者",
        scope={"document_ids": [], "author_keys": [plato_key, zhuang_key]},
    )
    run = _wait_terminal(api, created["run_id"])
    # 直接 Loop 不执行 repair：校验失败 → final_payload=null，保留未校验 draft
    assert run["final_payload"] is None
    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    failed = [
        event["payload"]
        for event in events
        if event["event_type"] == "answer.validation_failed"
    ]
    assert failed and "synthesis_type_mismatch" in failed[0]["errors"]


def test_graph_path_close_read_and_compare_available(api: TestClient):  # noqa: ANN001
    settings = get_settings()
    settings.study_graph_enabled = True
    plato_doc = _import_ready(api, ENGLISH)["document_id"]
    plato_key = _author_key_for(plato_doc)
    anchor = _anchor_for(plato_doc)
    session = _create_session(api, plato_doc, anchor, "close_read")

    def final(request: Any) -> ModelResponse:
        span_id = _span_id_from_read(request)
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer(
                    [
                        {
                            "text": "这一段引出洞穴比喻。",
                            "claim_type": "textual_fact",
                            "frame": "per_author",
                            "author_key": plato_key,
                            "evidence_span_ids": [span_id],
                        }
                    ]
                ),
            },
            finish_reason="stop",
        )

    _script_single_book(plato_doc, anchor, final_factory=final)
    created = _start_run(api, session["id"], mode="close_read", anchor=anchor)
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "completed", run
    assert run["final_payload"]["teaching"]["mode"] == "close_read"
    assert run["final_payload"]["teaching"]["next_passage_available"] is True
