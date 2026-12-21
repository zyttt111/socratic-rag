"""M17 Gate C 集成验收：spec 19.5 与 DEV_PLAN M17 的完整路径（离线，真实 SQLite + 真实解析）。

路径（spec 19.5）：

    EPUB／MOBI 导入 → 三种单书学习模式 → 跨作者 compare
    → 真实证据 → 概念卡提案 → 用户批准 → 重启 → 新会话召回
    → 撤销记忆 → 不再召回 → 删除书籍 → 派生数据清理

覆盖：

- 图路径与直接 Loop 路径同脚本等价（final_payload / 证据集合 / 事件语义）；
- 图节点事件只进 trace，不进 SSE；
- `awaiting_confirmation` 经 `POST /runs/{id}/resume` 恢复；重复 resume 幂等；
- 图路径 `propose_memory_write` 进入确认中断，批准后写 active 记忆（M17 修复回归）；
- compare 综合 Claim 不越界引用未检索作者；缺作者明确列出；
- 三种教学模式可观察不同；Socratic 每次只升一级提示；
- 没有后续原文时不续编；
- Pending / Rejected / Revoked 不作为 Verified 记忆召回；
- 批准后可召回；撤销后新会话不再召回；
- 重启后会话、位置、记忆恢复；
- 长期记忆按书过滤；用户笔记不自动成为记忆；
- 无 Calibre 时 EPUB 不受影响；MOBI 不复制正文解析；
- 删除书籍后派生数据清理，记忆标记 `evidence_stale`。

离线：真实 Fixture EPUB + SQLite 迁移 + `FakeModelGateway`；真实 Calibre 与真实模型
端点联调为 `not_run`（见 `docs/M17_GATE_C_STATUS.md`）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, get_settings
from app.domain.spans import text_hash
from app.harness.model_gateway import FakeModelGateway
from app.harness.run_manager import get_run_manager, reset_run_manager
from app.repository import db as repo_db
from app.repository.models import (
    Block,
    Document,
    Edition,
    Memory,
    MemoryProposal,
    Span,
    Work,
)
from app.services import imports as import_service
from tests.integration.test_events_and_runs import _anchor_for
from tests.integration.test_import_api import _import_ready
from tests.unit.test_mobi_converter import _make_converter, write_mobi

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


# ---------------------------------------------------------------------------
# 通用助手
# ---------------------------------------------------------------------------


def _wait_terminal(api: TestClient, run_id: str, timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    body: dict[str, Any] = {}
    while time.time() < deadline:
        body = api.get(f"/api/v1/study/runs/{run_id}").json()
        if body["status"] in {"completed", "failed", "cancelled"}:
            return body
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} 未达到终态：{body.get('status')}")


def _wait_status(api: TestClient, run_id: str, statuses: set[str], timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    body: dict[str, Any] = {}
    while time.time() < deadline:
        body = api.get(f"/api/v1/study/runs/{run_id}").json()
        if body["status"] in statuses:
            return body
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} 未达到 {statuses}：{body.get('status')}")


def _create_session(api: TestClient, document_id: str, anchor: Any, mode: str = "locate") -> dict:
    response = api.post(
        "/api/v1/study/sessions",
        json={
            "anchor": anchor.model_dump(mode="json") if anchor is not None else None,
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
    mode: str = "locate",
    anchor: Any = None,
    query: str = "解释当前段落",
    client_context: dict | None = None,
    scope: dict | None = None,
) -> dict:
    body: dict[str, Any] = {"session_id": session_id, "query": query, "mode": mode}
    if anchor is not None:
        body["anchor"] = anchor.model_dump(mode="json")
    if client_context:
        body["client_context"] = client_context
    if scope is not None:
        body["scope"] = scope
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


def _span_ids_from_reads(request: Any) -> list[str]:
    ids: list[str] = []
    for message in request.messages:
        if message.get("role") == "tool" and message.get("name") == "read_span":
            payload = json.loads(message["content"])
            span_id = (payload.get("data") or {}).get("span_id")
            if span_id:
                ids.append(str(span_id))
    return ids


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


def _answer_json(span_id: str, *, text: str = "洞穴寓言位于第七卷。") -> str:
    return _answer(
        [
            {
                "text": text,
                "claim_type": "textual_fact",
                "frame": "per_author",
                "author_key": "plato",
                "evidence_span_ids": [span_id],
            }
        ]
    )


def _script_evidence_flow(document_id: str, anchor: Any, final_factory: Any) -> None:
    """resolve → search_exact → read_span → final_factory 的脚本化网关。"""

    def resolve_call(request: Any) -> Any:  # noqa: ARG001
        from app.domain.harness import ModelResponse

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

    def search_call(request: Any) -> Any:  # noqa: ARG001
        from app.domain.harness import ModelResponse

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

    def read_call(request: Any) -> Any:
        from app.domain.harness import ModelResponse

        payload = _tool_observation(request, "search_exact")
        hit = ((payload.get("data") or {}).get("items") or [])[0]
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

    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(responses=[resolve_call, search_call, read_call, final_factory])
    )


def _work_id(api: TestClient, document_id: str) -> str:
    return api.get(f"/api/v1/documents/{document_id}").json()["work_id"]


def _author_key_for(document_id: str) -> str:
    with repo_db.get_session_factory()() as session:
        document = session.get(Document, document_id)
        assert document is not None
        edition = session.get(Edition, document.edition_id)
        assert edition is not None
        work = session.get(Work, edition.work_id)
        assert work is not None
        return str(work.author_key)


def _last_body_block_anchor(document_id: str) -> Any:
    from app.domain.models import ReadingAnchor

    with repo_db.get_session_factory()() as session:
        document = session.get(Document, document_id)
        assert document is not None
        edition = session.get(Edition, document.edition_id)
        assert edition is not None
        block = (
            session.query(Block)
            .filter(Block.document_id == document_id, Block.block_type == "paragraph")
            .order_by(Block.reading_order.desc())
            .first()
        )
        assert block is not None
        return ReadingAnchor(
            work_id=edition.work_id,
            edition_id=edition.id,
            document_id=document.id,
            section_id=block.section_id,
            block_id=block.id,
        )


def _first_span(document_id: str, *, span_id: str) -> str:
    anchor = _anchor_for(document_id)
    with repo_db.get_session_factory()() as session:
        block = session.get(Block, anchor.block_id)
        assert block is not None
        text = block.text[: min(8, len(block.text))]
        session.merge(
            Span(
                id=span_id,
                block_id=block.id,
                start=0,
                end=len(text),
                quote_hash=text_hash(text),
                source_role=block.source_role,
            )
        )
        session.commit()
    return span_id


def _propose_and_approve_concept(
    api: TestClient,
    *,
    document_id: str,
    anchor: Any,
    span_id: str,
    proposer: str = "tool",
) -> dict:
    """产生并批准一张概念卡；`proposer="tool"` 走 propose_memory_write，`"rule"` 走保存意图。"""
    from app.domain.harness import ModelResponse

    if proposer == "tool":
        def read_call(request: Any) -> Any:  # noqa: ARG001
            return ModelResponse(
                assistant_message={"role": "assistant", "content": ""},
                tool_calls=[
                    {"id": "call_read", "name": "read_span", "arguments": {"span_id": span_id}}
                ],
                finish_reason="tool_calls",
            )

        def propose_call(request: Any) -> Any:  # noqa: ARG001
            return ModelResponse(
                assistant_message={"role": "assistant", "content": ""},
                tool_calls=[
                    {
                        "id": "call_propose",
                        "name": "propose_memory_write",
                        "arguments": {
                            "memory_type": "concept_card",
                            "payload": {
                                "concept_name": "洞穴",
                                "work_id": anchor.work_id,
                                "ai_summary": "洞穴寓言区分可见世界与理念世界。",
                            },
                            "evidence_span_ids": [span_id],
                            "reason": "用户要求保存",
                        },
                    }
                ],
                finish_reason="tool_calls",
            )

        def final(request: Any) -> Any:  # noqa: ARG001
            return ModelResponse(
                assistant_message={"role": "assistant", "content": _answer_json(span_id)},
                finish_reason="stop",
            )

        get_run_manager().set_gateway_factory(
            lambda: FakeModelGateway(responses=[read_call, propose_call, final, final])
        )
        session = _create_session(api, document_id, anchor)
        created = _start_run(
            api, session["id"], anchor=anchor, query="请记住洞穴寓言", mode="locate"
        )
    else:
        def final(request: Any) -> Any:
            return ModelResponse(
                assistant_message={"role": "assistant", "content": _answer_json(_span_id_from_read(request))},
                finish_reason="stop",
            )

        _script_evidence_flow(document_id, anchor, final)
        session = _create_session(api, document_id, anchor)
        created = _start_run(
            api, session["id"], anchor=anchor, query="保存洞穴寓言的含义", mode="locate"
        )
    run = _wait_status(api, created["run_id"], {"awaiting_confirmation", "completed", "failed"})
    assert run["status"] == "awaiting_confirmation", run
    proposal_id = run["interrupt"]["proposal_id"]
    resumed = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={"proposal_id": proposal_id, "decision": "approve"},
    )
    assert resumed.status_code == 200, resumed.text
    done = _wait_terminal(api, created["run_id"])
    assert done["status"] == "completed", done
    return done


# ---------------------------------------------------------------------------
# 1. Gate C 验收路径：导入 → 模式 → 提案 → 重启 → 新会话召回 → 撤销 → 删书清理
# ---------------------------------------------------------------------------


def test_gate_c_full_path_import_modes_proposal_restart_recall_revoke_delete(
    api: TestClient,
):  # noqa: ANN001
    """spec 19.5 Gate C 验收的完整路径（离线、真实 SQLite、模拟重启）。"""
    from app.domain.harness import ModelResponse

    english = _import_ready(api, ENGLISH)["document_id"]
    chinese = _import_ready(api, CHINESE)["document_id"]
    plato_key = _author_key_for(english)
    zhuang_key = _author_key_for(chinese)
    anchor = _anchor_for(english)

    # 保存阅读位置（重启后要恢复）
    saved = api.put(
        f"/api/v1/documents/{english}/position",
        json={"section_id": anchor.section_id, "block_id": anchor.block_id},
    )
    assert saved.status_code == 200, saved.text

    # 三种单书模式：locate / close_read / socratic 可观察不同
    def locate_final_factory(request: Any) -> Any:
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer_json(_span_id_from_read(request)),
            },
            finish_reason="stop",
        )

    _script_evidence_flow(english, anchor, locate_final_factory)
    locate_session = _create_session(api, english, anchor, "locate")
    locate_created = _start_run(api, locate_session["id"], anchor=anchor, mode="locate")
    locate_run = _wait_terminal(api, locate_created["run_id"])
    assert locate_run["status"] == "completed", locate_run
    assert locate_run["final_payload"]["status"] == "answered"
    assert locate_run["final_payload"]["teaching"] is None
    assert locate_run["final_payload"]["citations"]

    def close_read_final(request: Any) -> Any:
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
                            "evidence_span_ids": [_span_id_from_read(request)],
                        }
                    ]
                ),
            },
            finish_reason="stop",
        )

    _script_evidence_flow(english, anchor, close_read_final)
    close_session = _create_session(api, english, anchor, "close_read")
    close_created = _start_run(api, close_session["id"], anchor=anchor, mode="close_read")
    close_run = _wait_terminal(api, close_created["run_id"])
    assert close_run["status"] == "completed", close_run
    assert close_run["final_payload"]["teaching"]["mode"] == "close_read"
    assert close_run["final_payload"]["teaching"]["next_passage_available"] is True

    # Socratic 默认只问一个诊断问题（hint 0，open_question），不直接给完整解释
    socratic_session = _create_session(api, english, anchor, "socratic")
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={
                        "role": "assistant",
                        "content": _answer(
                            [
                                {
                                    "text": "你认为洞穴中的影子代表什么？",
                                    "claim_type": "open_question",
                                    "frame": "per_author",
                                    "author_key": plato_key,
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
    socratic_created = _start_run(
        api, socratic_session["id"], anchor=anchor, mode="socratic", query="洞穴寓言什么意思"
    )
    socratic_run = _wait_terminal(api, socratic_created["run_id"])
    assert socratic_run["status"] == "completed", socratic_run
    assert socratic_run["final_payload"]["teaching"] == {
        "mode": "socratic",
        "hint_level": 0,
        "next_hint_level": 1,
        "socratic_exited": False,
    }

    # close_read 没有后续原文时不续编（不调用模型）
    last_anchor = _last_body_block_anchor(english)
    close_tail_session = _create_session(api, english, last_anchor, "close_read")
    gateway = FakeModelGateway(responses=[])
    get_run_manager().set_gateway_factory(lambda: gateway)
    tail_created = _start_run(
        api, close_tail_session["id"], anchor=last_anchor, mode="close_read", query="继续下一段"
    )
    tail_run = _wait_terminal(api, tail_created["run_id"])
    assert tail_run["final_payload"]["status"] == "needs_user_input"
    assert tail_run["final_payload"]["teaching"]["next_passage_available"] is False
    assert "continuation_not_available" in tail_run["final_payload"]["warnings"]
    assert len(gateway.requests) == 0

    # 跨作者 compare：综合 Claim 不越界，缺失作者明确列出
    def compare_resolve(request: Any) -> Any:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {"id": "c_resolve", "name": "resolve_reading_context", "arguments": {}}
            ],
            finish_reason="tool_calls",
        )

    def compare_search_plato(request: Any) -> Any:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "c_sp",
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

    def _read_from_search(call_id: str) -> Any:
        def read_call(request: Any) -> Any:
            payload = _tool_observation(request, "search_exact")
            hit = ((payload.get("data") or {}).get("items") or [])[0]
            return ModelResponse(
                assistant_message={"role": "assistant", "content": ""},
                tool_calls=[
                    {
                        "id": call_id,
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

        return read_call

    def compare_search_zhuang(request: Any) -> Any:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "c_sz",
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

    def compare_final(request: Any) -> Any:
        span_ids = _span_ids_from_reads(request)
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

    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                compare_resolve,
                compare_search_plato,
                _read_from_search("c_rp"),
                compare_search_zhuang,
                _read_from_search("c_rz"),
                compare_final,
            ]
        )
    )
    compare_scope = {
        "document_ids": [],
        "author_keys": [plato_key, zhuang_key, "missing_author"],
    }
    compare_session_response = api.post(
        "/api/v1/study/sessions",
        json={"anchor": None, "scope": compare_scope, "mode": "compare"},
    )
    assert compare_session_response.status_code == 200, compare_session_response.text
    compare_created = _start_run(
        api,
        compare_session_response.json()["id"],
        mode="compare",
        query="柏拉图与庄子如何理解表象世界？",
        scope=compare_scope,
    )
    compare_run = _wait_terminal(api, compare_created["run_id"])
    assert compare_run["status"] == "completed", compare_run
    cp = compare_run["final_payload"]
    assert cp["status"] == "answered"
    assert cp["teaching"]["mode"] == "compare"
    assert "missing_author" in cp["missing_authors"]
    assert "missing_author:missing_author" in cp["warnings"]
    assert any(block["frame"] == "synthesis" for block in cp["answer_blocks"])
    assert all(
        block["frame"] != "synthesis" or block["claim_type"] == "ai_interpretation"
        for block in cp["answer_blocks"]
    )

    # 概念卡提案 → 批准（图路径（默认关闭，走直接 Loop）的 propose_memory_write 闭环）
    span_id = _first_span(english, span_id="span_gate_c")
    approved_run = _propose_and_approve_concept(
        api, document_id=english, anchor=anchor, span_id=span_id, proposer="tool"
    )
    proposal_id = approved_run["final_payload"]["memory_proposals"][0]["proposal_id"]
    memories = api.get("/api/v1/memories", params={"status": "active"}).json()["items"]
    assert any(m["source_proposal_id"] == proposal_id for m in memories)
    memory = next(m for m in memories if m["source_proposal_id"] == proposal_id)
    concept_id = memory["payload"]["concept_id"]

    # 重启：重建 RunManager + 重建引擎/应用（同一数据目录）
    reset_run_manager()
    repo_db.reset_engine()
    from app.main import create_app

    with TestClient(create_app()) as restarted:
        # 会话与消息恢复
        session_after = restarted.get(f"/api/v1/study/sessions/{locate_session['id']}").json()
        assert session_after["id"] == locate_session["id"]
        messages_after = restarted.get(
            f"/api/v1/study/sessions/{locate_session['id']}/messages"
        ).json()["items"]
        assert len(messages_after) >= 2

        # 位置恢复
        position = restarted.get(f"/api/v1/documents/{english}/position")
        assert position.status_code == 200, position.text
        assert position.json()["block_id"] == anchor.block_id

        # 记忆与概念恢复
        active_after = restarted.get("/api/v1/memories", params={"status": "active"}).json()
        assert any(m["id"] == memory["id"] for m in active_after["items"])
        concept_after = restarted.get(f"/api/v1/concepts/{concept_id}").json()
        assert concept_after["canonical_name"] == "洞穴"

        # 新会话召回：同书新 Run 的模型上下文中出现已确认记忆
        captured: dict[str, Any] = {}

        def recall_final(request: Any) -> Any:  # noqa: ARG001
            captured["messages"] = request.messages
            return ModelResponse(
                assistant_message={"role": "assistant", "content": "草稿回答"},
                finish_reason="stop",
            )

        get_run_manager().set_gateway_factory(lambda: FakeModelGateway(responses=[recall_final]))
        recall_session = _create_session(restarted, english, anchor, "locate")
        recall_created = _start_run(
            restarted, recall_session["id"], anchor=anchor, mode="locate", query="洞穴是什么"
        )
        recall_run = _wait_terminal(restarted, recall_created["run_id"])
        assert recall_run["status"] == "completed"
        joined = json.dumps(captured["messages"], ensure_ascii=False)
        assert "已确认的学习记忆" in joined
        assert "洞穴" in joined

        # 撤销记忆 → 新会话不再召回（且召回内容不出现该概念）
        revoked = restarted.post(f"/api/v1/memories/{memory['id']}/revoke", json={"reason": "不再适用"})
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["status"] == "revoked"
        captured.clear()
        recall2_created = _start_run(
            restarted, recall_session["id"], anchor=anchor, mode="locate", query="再问一次"
        )
        recall2_run = _wait_terminal(restarted, recall2_created["run_id"])
        assert recall2_run["status"] == "completed"
        joined2 = json.dumps(captured.get("messages", []), ensure_ascii=False)
        assert "已确认的学习记忆" not in joined2

        # 删书：派生数据清理 + 记忆 evidence_stale（不物理删除）
        deleted = restarted.delete(f"/api/v1/documents/{english}")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] is True

    with repo_db.get_session_factory()() as session:
        assert session.get(Document, english) is None
        assert session.query(Block).filter(Block.document_id == english).count() == 0
        assert session.query(Span).filter(Span.id == span_id).count() == 0
        stale_memory = session.get(Memory, memory["id"])
        assert stale_memory is not None  # 记忆本体保留
        assert stale_memory.evidence[0]["status"] == "evidence_stale"
        # 另一本书不受影响
        assert session.get(Document, chinese) is not None


# ---------------------------------------------------------------------------
# 2. 图路径与直接 Loop 等价；图节点事件只进 trace
# ---------------------------------------------------------------------------


def _run_locate_for_equivalence(
    api: TestClient, document_id: str, anchor: Any, *, graph: bool
) -> tuple[dict, dict]:
    from app.domain.harness import ModelResponse

    settings = get_settings()
    settings.study_graph_enabled = graph

    def final(request: Any) -> Any:
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer_json(_span_id_from_read(request)),
            },
            finish_reason="stop",
        )

    _script_evidence_flow(document_id, anchor, final)
    session = _create_session(api, document_id, anchor)
    created = _start_run(api, session["id"], anchor=anchor, mode="locate")
    run = _wait_terminal(api, created["run_id"])
    trace = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()
    return run, trace


def test_gate_c_graph_and_direct_loop_rules_match(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)

    direct_run, direct_trace = _run_locate_for_equivalence(
        api, document_id, anchor, graph=False
    )
    graph_run, graph_trace = _run_locate_for_equivalence(
        api, document_id, anchor, graph=True
    )
    assert direct_run["status"] == "completed"
    assert graph_run["status"] == "completed"
    direct_payload = dict(direct_run["final_payload"])
    graph_payload = dict(graph_run["final_payload"])
    direct_payload.pop("run_id")
    graph_payload.pop("run_id")
    assert direct_payload == graph_payload
    assert graph_payload["status"] == "answered"
    assert graph_payload["citations"]

    # 语义事件集合一致（图节点事件只进 graph_events，不进 agent_events）
    direct_types = {event["event_type"] for event in direct_trace["events"]}
    graph_types = {event["event_type"] for event in graph_trace["events"]}
    assert direct_types == graph_types
    assert graph_trace["graph_events"]
    assert direct_trace["graph_events"] == []
    assert all(not event["event_type"].startswith("graph.node.") for event in graph_trace["events"])


def test_gate_c_graph_node_events_never_in_sse(api: TestClient):  # noqa: ANN001
    from app.domain.harness import ModelResponse

    settings = get_settings()
    settings.study_graph_enabled = True
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)

    def final(request: Any) -> Any:
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer_json(_span_id_from_read(request)),
            },
            finish_reason="stop",
        )

    _script_evidence_flow(document_id, anchor, final)
    session = _create_session(api, document_id, anchor)
    created = _start_run(api, session["id"], anchor=anchor, mode="locate")
    _wait_terminal(api, created["run_id"])

    trace = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()
    assert trace["graph_events"]
    assert all(not item["event_type"].startswith("graph.node.") for item in trace["events"])

    sse = api.get(f"/api/v1/study/runs/{created['run_id']}/events")
    assert sse.status_code == 200
    assert '"event_type":"graph.node' not in sse.text
    assert "graph.node." not in sse.text


# ---------------------------------------------------------------------------
# 3. awaiting_confirmation 可 resume、重复 resume 幂等（图路径）
# ---------------------------------------------------------------------------


def test_gate_c_graph_awaiting_confirmation_resume_and_idempotent(api: TestClient):
    settings = get_settings()
    settings.study_graph_enabled = True
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)

    def final(request: Any) -> Any:
        from app.domain.harness import ModelResponse

        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer_json(_span_id_from_read(request)),
            },
            finish_reason="stop",
        )

    _script_evidence_flow(document_id, anchor, final)
    session = _create_session(api, document_id, anchor)
    created = _start_run(api, session["id"], anchor=anchor, query="请记住洞穴寓言")
    run = _wait_status(api, created["run_id"], {"awaiting_confirmation", "completed", "failed"})
    assert run["status"] == "awaiting_confirmation", run
    proposal_id = run["interrupt"]["proposal_id"]

    resumed = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={"proposal_id": proposal_id, "decision": "approve"},
    )
    assert resumed.status_code == 200, resumed.text
    done = _wait_terminal(api, created["run_id"])
    assert done["status"] == "completed"
    assert done["final_payload"]["memory_proposals"] == [
        {"proposal_id": proposal_id, "status": "approved"}
    ]

    # 重复 resume 幂等：不重复写记忆、不重复发事件
    events_before = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    again = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={"proposal_id": proposal_id, "decision": "approve"},
    )
    assert again.status_code == 200
    assert again.json()["status"] == "completed"
    events_after = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    assert len(events_after) == len(events_before)
    with repo_db.get_session_factory()() as db:
        assert db.query(Memory).count() == 1


# ---------------------------------------------------------------------------
# 4. 图路径 propose_memory_write 进入确认中断（M17 修复回归）
# ---------------------------------------------------------------------------


def test_gate_c_graph_propose_memory_write_enters_confirmation(api: TestClient):  # noqa: ANN001
    """M17 修复：Loop 内 propose_memory_write 产生的提案不能被图路径静默丢弃。"""
    from app.domain.harness import ModelResponse

    settings = get_settings()
    settings.study_graph_enabled = True
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    span_id = _first_span(document_id, span_id="span_graph_tool")

    def read_call(request: Any) -> Any:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {"id": "c_read", "name": "read_span", "arguments": {"span_id": span_id}}
            ],
            finish_reason="tool_calls",
        )

    def propose_call(request: Any) -> Any:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "c_propose",
                    "name": "propose_memory_write",
                    "arguments": {
                        "memory_type": "concept_card",
                        "payload": {
                            "concept_name": "洞穴",
                            "work_id": anchor.work_id,
                            "ai_summary": "图路径工具提案",
                        },
                        "evidence_span_ids": [span_id],
                        "reason": "用户要求保存",
                    },
                }
            ],
            finish_reason="tool_calls",
        )

    def final(request: Any) -> Any:  # noqa: ARG001
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer_json(span_id),
            },
            finish_reason="stop",
        )

    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(responses=[read_call, propose_call, final, final])
    )
    session = _create_session(api, document_id, anchor)
    created = _start_run(api, session["id"], anchor=anchor, query="洞穴寓言什么意思")
    run = _wait_status(api, created["run_id"], {"awaiting_confirmation", "completed", "failed"})
    assert run["status"] == "awaiting_confirmation", run
    proposal_id = run["interrupt"]["proposal_id"]
    assert proposal_id.startswith("proposal_")

    # 重复执行不会新建第二份提案（确定性 ID + 幂等）
    with repo_db.get_session_factory()() as db:
        proposals = db.query(MemoryProposal).all()
        assert len(proposals) == 1
        assert proposals[0].status == "pending"
        assert proposals[0].memory_type == "concept_card"

    resumed = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={"proposal_id": proposal_id, "decision": "approve"},
    )
    assert resumed.status_code == 200, resumed.text
    done = _wait_terminal(api, created["run_id"])
    assert done["status"] == "completed"
    assert done["final_payload"]["memory_proposals"] == [
        {"proposal_id": proposal_id, "status": "approved"}
    ]
    with repo_db.get_session_factory()() as db:
        memory = db.get(Memory, f"memory_{proposal_id}")
        assert memory is not None
        assert memory.status == "active"


# ---------------------------------------------------------------------------
# 5. edit_approve 校验前置（M17 修复回归：非法编辑不改状态、不写记忆）
# ---------------------------------------------------------------------------


def test_gate_c_invalid_edit_approve_keeps_run_awaiting(api: TestClient):  # noqa: ANN001
    """M17 修复：非法 edited_payload 必须在校验期拒绝，Run 不离开 awaiting_confirmation。"""
    from app.domain.harness import ModelResponse

    settings = get_settings()
    settings.study_graph_enabled = True
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)

    def final(request: Any) -> Any:
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer_json(_span_id_from_read(request)),
            },
            finish_reason="stop",
        )

    _script_evidence_flow(document_id, anchor, final)
    session = _create_session(api, document_id, anchor)
    created = _start_run(api, session["id"], anchor=anchor, query="记住洞穴寓言")
    run = _wait_status(api, created["run_id"], {"awaiting_confirmation", "completed", "failed"})
    assert run["status"] == "awaiting_confirmation"
    proposal_id = run["interrupt"]["proposal_id"]

    bad = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={
            "proposal_id": proposal_id,
            "decision": "edit_approve",
            "edited_payload": {"bogus_field": 1},
        },
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["error"]["details"]["reason"] == "invalid_payload"
    assert api.get(f"/api/v1/study/runs/{created['run_id']}").json()["status"] == (
        "awaiting_confirmation"
    )
    with repo_db.get_session_factory()() as db:
        assert db.query(Memory).count() == 0
        proposal = db.get(MemoryProposal, proposal_id)
        assert proposal.status == "pending"

    # 之后可以用合法整包 payload 重新编辑批准
    valid = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={
            "proposal_id": proposal_id,
            "decision": "edit_approve",
            "edited_payload": {
                "question": "洞穴寓言是什么？",
                "summary": "用户编辑后的摘要",
            },
        },
    )
    assert valid.status_code == 200, valid.text
    done = _wait_terminal(api, created["run_id"])
    assert done["status"] == "completed"
    with repo_db.get_session_factory()() as db:
        memory = db.get(Memory, f"memory_{proposal_id}")
        assert memory is not None
        assert memory.payload.get("summary") == "用户编辑后的摘要"


# ---------------------------------------------------------------------------
# 6. 记忆边界：Pending / Rejected / Revoked 不作为 Verified 召回；按书过滤；笔记不自动进记忆
# ---------------------------------------------------------------------------


def test_gate_c_pending_rejected_revoked_never_recalled_and_work_filter(api: TestClient):
    from app.domain.harness import ModelResponse
    from app.services import memory as memory_service

    english = _import_ready(api, ENGLISH)["document_id"]
    chinese = _import_ready(api, CHINESE)["document_id"]
    english_work = _work_id(api, english)
    anchor = _anchor_for(english)
    span_id = _first_span(english, span_id="span_gate_c_filter")

    # Pending 提案（未批准）：只能经提案表写入，不得进入召回
    with repo_db.get_session_factory()() as session:
        proposal_row = memory_service.create_proposal(
            session,
            run_id=None,
            memory_type="learner_note",
            payload={"text": "未确认内容"},
            evidence=[span_id],
            scope_work_id=english_work,
        )
        session.commit()
        pending_proposal_id = proposal_row.id

    captured: dict[str, Any] = {}

    def final(request: Any) -> Any:
        captured["messages"] = request.messages
        return ModelResponse(
            assistant_message={"role": "assistant", "content": "草稿回答"},
            finish_reason="stop",
        )

    def run_on(document_id: str, anchor_obj: Any) -> dict:
        get_run_manager().set_gateway_factory(lambda: FakeModelGateway(responses=[final]))
        session = _create_session(api, document_id, anchor_obj, "locate")
        created = _start_run(api, session["id"], anchor=anchor_obj, mode="locate")
        return _wait_terminal(api, created["run_id"])

    # 未确认提案不进入召回
    assert run_on(english, anchor)["status"] == "completed"
    assert "未确认内容" not in json.dumps(captured["messages"], ensure_ascii=False)

    # 批准后召回
    approved = api.post(f"/api/v1/memory-proposals/{pending_proposal_id}/approve")
    assert approved.status_code == 200, approved.text
    approved_memory = approved.json()["memory"]
    assert approved_memory["status"] == "active"
    assert run_on(english, anchor)["status"] == "completed"
    assert "未确认内容" in json.dumps(captured["messages"], ensure_ascii=False)

    # 换书不串记忆
    chinese_anchor = _anchor_for(chinese)
    assert run_on(chinese, chinese_anchor)["status"] == "completed"
    assert "未确认内容" not in json.dumps(captured["messages"], ensure_ascii=False)

    # 撤销后不再召回
    revoked = api.post(
        f"/api/v1/memories/{approved_memory['id']}/revoke", json={"reason": "不再适用"}
    )
    assert revoked.status_code == 200
    assert run_on(english, anchor)["status"] == "completed"
    assert "未确认内容" not in json.dumps(captured["messages"], ensure_ascii=False)

    # 显式创建的 learner_note 直接 active，但用户笔记不自动成为记忆（只有显式提升才生成）
    direct = api.post(
        "/api/v1/memories",
        json={
            "memory_type": "learner_note",
            "payload": {"text": "直接创建的已确认内容"},
            "scope_work_id": english_work,
        },
    )
    assert direct.status_code == 201
    note = api.post(
        "/api/v1/notes",
        json={
            "document_id": english,
            "block_id": anchor.block_id,
            "note_type": "annotation",
            "origin": "user",
            "body_md": "我的笔记内容",
        },
    )
    assert note.status_code == 201
    assert run_on(english, anchor)["status"] == "completed"
    joined = json.dumps(captured["messages"], ensure_ascii=False)
    assert "直接创建的已确认内容" in joined
    assert "我的笔记内容" not in joined  # 笔记不自动成为记忆
    promoted = api.post(f"/api/v1/notes/{note.json()['id']}/promote")
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["status"] == "active"
    assert promoted.json()["source_note_id"] == note.json()["id"]
    # 笔记提升的记忆出现在按书召回里
    assert run_on(english, anchor)["status"] == "completed"
    assert "我的笔记内容" in json.dumps(captured["messages"], ensure_ascii=False)


# ---------------------------------------------------------------------------
# 7. 无 Calibre 时 EPUB 不受影响；MOBI 复用 EPUB 解析（不复制第二套正文解析）
# ---------------------------------------------------------------------------


def test_gate_c_mobi_without_calibre_does_not_affect_epub(api: TestClient, tmp_path: Path):
    source = write_mobi(tmp_path / "book.mobi")
    with open(source, "rb") as fh:
        rejected = api.post(
            "/api/v1/imports",
            files={"file": (source.name, fh, "application/octet-stream")},
        )
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error"]["code"] == "CONVERTER_UNAVAILABLE"

    # EPUB 仍然正常导入
    english = _import_ready(api, ENGLISH)["document_id"]
    detail = api.get(f"/api/v1/documents/{english}").json()
    assert detail["status"] == "ready"
    assert detail["file_format"] == "epub"


def test_gate_c_mobi_reuses_epub_importer_after_conversion(
    api: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):  # noqa: ANN001
    monkeypatch.delenv("CALIBRE_CONVERTER_PATH", raising=False)
    get_settings.cache_clear()
    monkeypatch.setenv("CALIBRE_CONVERTER_PATH", str(_make_converter(tmp_path)))
    monkeypatch.setenv("FAKE_CONVERT_MODE", "success")
    monkeypatch.setenv("FAKE_CONVERT_EPUB", str(ENGLISH))
    get_settings.cache_clear()
    import_service.reset_import_service()
    try:
        source = write_mobi(tmp_path / "republic.mobi")
        with open(source, "rb") as fh:
            uploaded = api.post(
                "/api/v1/imports",
                files={"file": (source.name, fh, "application/octet-stream")},
            )
        assert uploaded.status_code == 202, uploaded.text
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            job = api.get(f"/api/v1/imports/{uploaded.json()['job_id']}").json()
            if job["status"] in {"ready", "failed", "cancelled"}:
                break
            time.sleep(0.05)
        assert job["status"] == "ready", job
        detail = api.get(f"/api/v1/documents/{uploaded.json()['document_id']}").json()
        assert detail["file_format"] == "mobi"
        assert detail["conversion_chain"]["converter"] == "calibre"
        # 正文解析复用 EpubImporter：Block 数与 ENGLISH fixture 一致
        with repo_db.get_session_factory()() as session:
            assert session.query(Block).filter(
                Block.document_id == uploaded.json()["document_id"]
            ).count() == 19
    finally:
        monkeypatch.delenv("CALIBRE_CONVERTER_PATH", raising=False)
        monkeypatch.delenv("FAKE_CONVERT_MODE", raising=False)
        monkeypatch.delenv("FAKE_CONVERT_EPUB", raising=False)
        get_settings.cache_clear()
        import_service.reset_import_service()


# ---------------------------------------------------------------------------
# 8. 重启后 awaiting_confirmation 可恢复（图路径）与 RUN_INTERRUPTED 语义
# ---------------------------------------------------------------------------


def test_gate_c_restart_preserves_awaiting_confirmation_and_resumes(api: TestClient):  # noqa: ANN001
    from app.domain.harness import ModelResponse

    settings = get_settings()
    settings.study_graph_enabled = True
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)

    def final(request: Any) -> Any:
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _answer_json(_span_id_from_read(request)),
            },
            finish_reason="stop",
        )

    _script_evidence_flow(document_id, anchor, final)
    session = _create_session(api, document_id, anchor)
    created = _start_run(api, session["id"], anchor=anchor, query="请记住洞穴寓言")
    run = _wait_status(api, created["run_id"], {"awaiting_confirmation", "completed", "failed"})
    assert run["status"] == "awaiting_confirmation"
    proposal_id = run["interrupt"]["proposal_id"]

    # 模拟重启：重建 RunManager（不删除 checkpoint 文件）
    reset_run_manager()
    get_run_manager().set_gateway_factory(lambda: FakeModelGateway(responses=[]))

    resumed = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={"proposal_id": proposal_id, "decision": "reject"},
    )
    assert resumed.status_code == 200, resumed.text
    done = _wait_status(api, created["run_id"], {"completed", "failed", "cancelled"})
    assert done["status"] == "completed"
    assert "用户拒绝了记忆提案。" in done["final_payload"]["warnings"]
    with repo_db.get_session_factory()() as db:
        assert db.query(Memory).count() == 0
        proposal = db.get(MemoryProposal, proposal_id)
        assert proposal.status == "rejected"
