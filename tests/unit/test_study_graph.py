"""M12 LangGraph Study Graph：纯函数测试（条件边、evidence_gate、状态裁剪、dedupe_key）。"""

from __future__ import annotations

import json
from typing import Any

from app.agent.state import StudyState, strip_evidence_text, to_checkpoint_state
from app.agent.study_graph import (
    after_agent_loop,
    after_ask_user,
    after_collect_evidence,
    after_evidence_gate,
    after_maybe_propose_memory,
    after_resolve_context,
    after_validate,
    evidence_gate,
)
from app.harness.events import EventEmitter, SqliteEventStore


def test_after_resolve_context_routes_to_ask_user_or_learner_context():
    assert after_resolve_context(StudyState(context_failed=True)) == "ask_user"
    assert after_resolve_context(StudyState(context_failed=False)) == "load_learner_context"


def test_after_ask_user_only_proceeds_when_context_resolved():
    # 非 compare 模式恢复后已有有效 Anchor → 正常继续
    assert (
        after_ask_user(
            StudyState(mode="locate", context_failed=False, anchor={"block_id": "blk_1"})
        )
        == "load_learner_context"
    )
    # compare 作者候选恢复后可能没有 Anchor，但 context_failed=False → 允许继续
    assert (
        after_ask_user(
            StudyState(mode="compare", context_failed=False, scope={"author_keys": ["plato"]})
        )
        == "load_learner_context"
    )
    # 恢复后 context_failed=True 或无 Anchor（非 compare）→ 确定性拒答，不进入 Loop
    assert (
        after_ask_user(
            StudyState(mode="locate", context_failed=True, anchor={"block_id": "blk_1"})
        )
        == "insufficient_evidence"
    )
    assert (
        after_ask_user(StudyState(mode="locate", context_failed=False, anchor=None))
        == "insufficient_evidence"
    )


def test_after_agent_loop_and_collect_evidence_stop_on_loop_outcome():
    assert after_agent_loop(StudyState(loop_outcome={"status": "cancelled"})) == "__end__"
    assert after_agent_loop(StudyState(loop_outcome=None)) == "collect_evidence"
    assert after_collect_evidence(StudyState(loop_outcome={"status": "failed"})) == "__end__"
    assert after_collect_evidence(StudyState(loop_outcome=None)) == "evidence_gate"


def _packet(items: list[dict[str, Any]] | None = None, *, missing: list[str] | None = None):
    return {
        "groups": [
            {
                "author_key": "plato",
                "author_name": "柏拉图",
                "work_ids": [],
                "items": items or [],
                "coverage": "found" if items else "no_relevant_passage",
            }
        ],
        "missing_authors": list(missing or []),
    }


def _item(span_id: str = "span_1") -> dict[str, Any]:
    return {
        "span_id": span_id,
        "document_id": "doc_x",
        "author_key": "plato",
        "work_title": "理想国",
        "section_path": [],
        "block_id": "blk_1",
        "start": 0,
        "end": 4,
        "exact_text": "原文",
        "source_role": "primary_text",
    }


def test_evidence_gate_with_evidence_routes_to_draft():
    state = StudyState(evidence_packets=[_packet([_item()])])
    update = evidence_gate(state)
    assert update["gate_result"]["has_evidence"] is True
    assert update["gate_result"]["retryable"] is False
    state.update(update)
    assert after_evidence_gate(state) == "draft_structured_answer"


def test_evidence_gate_without_evidence_retries_once_then_stops():
    state = StudyState(evidence_packets=[_packet([])], exhausted_strategies=[])
    update = evidence_gate(state)
    assert update["gate_result"]["has_evidence"] is False
    assert update["gate_result"]["retryable"] is True
    state.update(update)
    assert after_evidence_gate(state) == "refine_retrieval"

    # refine_count=1 后不再重试
    state.update({"refine_count": 1})
    update2 = evidence_gate(state)
    assert update2["gate_result"]["retryable"] is False
    state.update(update2)
    assert after_evidence_gate(state) == "insufficient_evidence"


def test_evidence_gate_does_not_bypass_exhausted_strategies():
    state = StudyState(
        evidence_packets=[_packet([])],
        exhausted_strategies=["exact", "semantic"],
    )
    update = evidence_gate(state)
    assert update["gate_result"]["retryable"] is False
    state.update(update)
    assert after_evidence_gate(state) == "insufficient_evidence"


def test_evidence_gate_reports_missing_authors():
    state = StudyState(evidence_packets=[_packet([_item()], missing=["zhuang"])])
    update = evidence_gate(state)
    assert update["gate_result"]["missing_authors"] == ["zhuang"]


def test_after_validate_repair_limit_and_unfixable():
    assert after_validate(StudyState(validation_errors=[]), 2) == "apply_teaching_policy"
    assert after_validate(
        StudyState(validation_errors=["unknown_span"], unfixable=False, retry_count=0), 2
    ) == "repair_answer"
    assert after_validate(
        StudyState(validation_errors=["unknown_span"], unfixable=False, retry_count=2), 2
    ) == "failed_or_abstain"
    assert after_validate(
        StudyState(validation_errors=["span_integrity_error"], unfixable=True, retry_count=0), 2
    ) == "failed_or_abstain"


def test_after_maybe_propose_memory_routes_to_confirmation_or_checkpoint():
    state = StudyState(memory_proposal_ids=["proposal_run_1_1"], interrupt={"kind": "await_confirmation"})
    assert after_maybe_propose_memory(state) == "await_confirmation"
    assert after_maybe_propose_memory(StudyState(memory_proposal_ids=[])) == "checkpoint"


def test_to_checkpoint_state_strips_exact_text():
    state = StudyState(evidence_packets=[_packet([_item()])])
    trimmed = to_checkpoint_state(state)
    item = trimmed["evidence_packets"][0]["groups"][0]["items"][0]
    assert "exact_text" not in item
    assert item["span_id"] == "span_1"
    # 原始状态不被修改
    assert state["evidence_packets"][0]["groups"][0]["items"][0]["exact_text"] == "原文"
    assert strip_evidence_text(state["evidence_packets"])[0]["groups"][0]["items"][0]["span_id"] == "span_1"


def test_event_emitter_dedupe_key_returns_existing_event(migrated_engine):  # noqa: ANN001, ARG001
    from app.domain.models import BookScope
    from app.repository import db as repo_db
    from app.repository import study as study_repo

    with repo_db.get_session_factory()() as session:
        s = study_repo.create_session(
            session, anchor=None, scope=BookScope(), mode="locate", session_id="session_dedupe"
        )
        run = study_repo.create_run(session, session_id=s.id, model_name="fake", run_id="run_dedupe")
        session.commit()
        assert run.id == "run_dedupe"

    emitter = EventEmitter("run_dedupe", SqliteEventStore(repo_db.get_session_factory()))
    first = emitter.emit("answer.ready", {"status": "answered"}, dedupe_key="answer.ready:attempt_0")
    again = emitter.emit("answer.ready", {"status": "answered"}, dedupe_key="answer.ready:attempt_0")
    assert again.sequence == first.sequence
    assert again.payload.get("dedupe_key") == "answer.ready:attempt_0"
    second = emitter.emit("answer.ready", {"status": "answered"}, dedupe_key="answer.ready:attempt_1")
    assert second.sequence == first.sequence + 1
    events = SqliteEventStore(repo_db.get_session_factory())
    from app.harness.events import list_events

    rows = list_events(events, "run_dedupe")
    assert len(rows) == 2
    assert json.dumps(rows[0].payload, ensure_ascii=False).find("dedupe_key") >= 0
