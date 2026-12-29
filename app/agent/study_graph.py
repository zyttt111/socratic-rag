"""LangGraph Study Graph 与 Checkpoint（DEVELOPMENT_SPEC 11、11.5–11.10，M12/v1.9）。

职责边界（spec 11.0）：
- 图只做编排：节点条件边、中断/恢复、checkpoint、节点 trace；
- 不复制 Span/哈希/证据校验（调用 `app/agent/output.py` 与 `app/services/evidence.py`）；
- 不直接写 `agent_events` 的生命周期事件（执行器负责 `run.started`/终态），
  节点事件只写 `GRAPH_TRACE_PATH` 的 JSONL；
- `StudyState` 不保存原文切片（`to_checkpoint_state` 裁剪 `exact_text`）。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.agent import output as output_service
from app.agent.prompts import load_prompt, render_prompt
from app.agent.state import InterruptInfo, StudyState, to_checkpoint_state
from app.config import Settings
from app.domain.enums import AnswerStatus, StudyMode
from app.domain.harness import AgentLoopRequest, ModelRequest
from app.domain.models import BookScope, EvidencePacket, ReadingAnchor, StudyAnswer
from app.harness.agent_loop import AgentLoop
from app.harness.cancellation import CancellationToken
from app.harness.events import EventEmitter
from app.harness.model_gateway import GatewayError
from app.harness.tool_runtime import ToolRuntime
from app.repository import books as books_repo
from app.repository import study as study_repo
from app.repository.db import get_session_factory
from app.retrieval import context as context_service
from app.services import citation_renderer
from app.services import evidence as evidence_service
from app.services import memory as memory_service
from app.services import teaching as teaching_service
from app.services.errors import ServiceError

logger = logging.getLogger("app.agent.study_graph")

SAVE_INTENT_WORDS = ("保存", "记住", "记下来")
TRACE_EVENTS = frozenset(
    {
        "graph.node.start",
        "graph.node.end",
        "graph.node.error",
        "graph.node.interrupt",
        "graph.node.resume",
    }
)
_TRACE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 事件去重包装
# ---------------------------------------------------------------------------


# 【重放防重】图恢复时节点会从头重放，节点内发的事件若没指定 dedupe_key，这里按计数器补一个默认 key。
class DedupingEmitter:
    """给事件补确定性 `dedupe_key` 并交给真实 `EventEmitter`（spec 11.9）。"""

    def __init__(self, emitter: EventEmitter) -> None:
        self._emitter = emitter
        self._counters: dict[str, int] = {}

    def emit(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        dedupe_key: str | None = None,
    ) -> Any:
        if dedupe_key is None:
            index = self._counters.get(event_type, 0)
            self._counters[event_type] = index + 1
            dedupe_key = f"{event_type}:{index}"
        return self._emitter.emit(event_type, payload or {}, dedupe_key=dedupe_key)


# ---------------------------------------------------------------------------
# graph_trace.jsonl（spec 11.8）
# ---------------------------------------------------------------------------


class GraphTraceWriter:
    def __init__(self, settings: Settings, run_id: str, session_id: str):
        self._path = settings.resolved_graph_trace_path
        self.run_id = run_id
        self.session_id = session_id

    def write(
        self,
        *,
        node: str,
        event: str,
        attempt: int = 0,
        status: str = "ok",
        elapsed_ms: int = 0,
        error_code: str | None = None,
    ) -> None:
        if event not in TRACE_EVENTS:
            return
        record = {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "node": node,
            "event": event,
            "attempt": attempt,
            "status": status,
            "elapsed_ms": elapsed_ms,
            "error_code": error_code,
            "created_at": datetime.now(UTC).isoformat(),
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with _TRACE_LOCK, open(self._path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001 - trace 写失败不影响 Run
            logger.warning("graph_trace.jsonl 写入失败（不影响 Run）")


# ---------------------------------------------------------------------------
# 纯函数：条件边与 evidence_gate（可单测）
# ---------------------------------------------------------------------------


# 【条件边（Routing）】纯函数：根据当前 state 决定下一个去哪个节点，返回的是节点名字符串，不写库不调模型。
def after_resolve_context(state: StudyState) -> str:
    return "ask_user" if state.get("context_failed") else "load_learner_context"


def after_resolve_scope(state: StudyState) -> str:
    return "ask_user" if state.get("context_failed") else "run_agent_loop"


def after_agent_loop(state: StudyState) -> str:
    return END if state.get("loop_outcome") else "collect_evidence"


def after_collect_evidence(state: StudyState) -> str:
    return END if state.get("loop_outcome") else "evidence_gate"


# 【证据门禁 - 纯代码不调模型】决定“证据够不够起草”。
# has_evidence：只要有至少一条证据就放行去写答案；
# retryable：完全没证据，且非讨论模式，且 refine_count < 1（最多补检索 1 次），且还有没试过的检索策略才允许重试。
def evidence_gate(state: StudyState) -> dict[str, Any]:
    """确定性证据门禁（spec 11.6）：不调用模型，不接受模型“证据足够”的声明。"""
    packets = state.get("evidence_packets") or []
    items = [
        item
        for packet in packets
        for group in packet.get("groups") or []
        for item in group.get("items") or []
    ]
    has_evidence = bool(items)
    refine_count = int(state.get("refine_count") or 0)
    exhausted = set(state.get("exhausted_strategies") or [])
    has_unexhausted = bool({"exact", "semantic"} - exhausted)
    # v1.12（M13b）：用户显式选择一般性讨论时不要求先检索到证据。
    discussion_requested = bool(state.get("discussion_requested") or state.get("discussion_mode"))
    retryable = (
        (not has_evidence) and (not discussion_requested) and refine_count < 1 and has_unexhausted
    )
    missing: list[str] = []
    for packet in packets:
        for key in packet.get("missing_authors") or []:
            if key not in missing:
                missing.append(key)
    return {
        "gate_result": {
            "has_evidence": has_evidence,
            "retryable": retryable,
            "missing_authors": missing,
        }
    }


def after_evidence_gate(state: StudyState) -> str:
    if state.get("discussion_requested") or state.get("discussion_mode"):
        return "draft_structured_answer"
    gate = state.get("gate_result") or {}
    if gate.get("has_evidence"):
        return "draft_structured_answer"
    if gate.get("retryable"):
        return "refine_retrieval"
    return "insufficient_evidence"


# 【校验后的三路分支】没错 -> 去套教学模式（apply_teaching_policy）；
# 有错但不可修复（如引用哈希被篡改）或修复次数已满 -> 去兜底（失败或拒答）；
# 可修复且未超次数（默认 max_repair_attempts=2） -> 去 repair_answer 修完再回到 validate_answer 复检。
def after_validate(state: StudyState, max_repair_attempts: int) -> str:
    if not state.get("validation_errors"):
        return "apply_teaching_policy"
    if state.get("unfixable"):
        return "failed_or_abstain"
    if int(state.get("retry_count") or 0) < max_repair_attempts:
        return "repair_answer"
    return "failed_or_abstain"


def after_maybe_propose_memory(state: StudyState) -> str:
    info = state.get("interrupt") or {}
    if state.get("memory_proposal_ids") and info.get("kind") == "await_confirmation":
        return "await_confirmation"
    return "checkpoint"


def after_ask_user(state: StudyState) -> str:
    """ask_user 恢复后必须已解除上下文缺失；否则确定性拒答，不带病进入 Loop。"""
    if state.get("context_failed"):
        return "insufficient_evidence"
    if state.get("mode") != StudyMode.COMPARE.value and not state.get("anchor"):
        return "insufficient_evidence"
    return "load_learner_context"


# ---------------------------------------------------------------------------
# 运行上下文
# ---------------------------------------------------------------------------


@dataclass
class GraphRuntime:
    settings: Settings
    gateway: Any
    emitter: DedupingEmitter
    run_id: str
    session_id: str
    cancel_token: CancellationToken
    trace: GraphTraceWriter


@dataclass
class GraphOutcome:
    interrupted: bool
    state: dict[str, Any]
    interrupt: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# 节点实现
# ---------------------------------------------------------------------------


def _session():
    return get_session_factory()()


def _save_memory_requested(state: StudyState) -> bool:
    query = str(state.get("user_query") or "")
    return bool(state.get("save_memory")) or any(word in query for word in SAVE_INTENT_WORDS)


def _packets(state: StudyState) -> list[EvidencePacket]:
    """从状态恢复 EvidencePacket；原文切片只从数据库按 span_id 现切（不信任 checkpoint）。"""
    raw = state.get("evidence_packets") or []
    if not raw:
        return []
    # checkpoint 裁剪了 exact_text，因此总是按 span_id 从 blocks 重新切片。
    span_ids = [
        str(item.get("span_id"))
        for packet in raw
        for group in packet.get("groups") or []
        for item in group.get("items") or []
        if item.get("span_id")
    ]
    scope = BookScope.model_validate(state.get("scope") or {})
    anchor = ReadingAnchor.model_validate(state["anchor"]) if state.get("anchor") else None
    with _session() as session:
        packet = evidence_service.build_evidence_packet(
            session,
            span_ids=span_ids,
            scope=scope,
            anchor=anchor,
            missing_author_keys=list((state.get("scope") or {}).get("author_keys") or []),
        )
        return [packet]


def _teaching_context(
    state: StudyState, mode: StudyMode
) -> dict[str, Any]:
    """本次 Run 的教学上下文（来自 classify_intent 时写入的 state，缺失时按 state 兜底）。"""
    return {
        "hint_level": int(state.get("hint_level") or 0),
        "socratic_exited": bool(state.get("socratic_exited")),
        "continuation_requested": bool(state.get("continuation_requested")),
        "next_passage_available": bool(state.get("next_passage_available", True)),
        "next_block_id": state.get("next_block_id"),
        "requested_authors": list(state.get("requested_authors") or []),
    }


def _teaching_for_abstain(
    state: StudyState, mode: StudyMode, packets: list[EvidencePacket]
) -> dict[str, Any] | None:
    if state.get("discussion_requested") or state.get("discussion_mode"):
        return None
    return teaching_service.build_teaching(
        mode,
        hint_level=int(state.get("hint_level") or 0),
        socratic_exited=bool(state.get("socratic_exited")),
        close_read_next_available=bool(state.get("next_passage_available", True)),
        requested_authors=list(state.get("requested_authors") or []),
        missing_authors=teaching_service.missing_authors_from_packets(packets),
    )


def _ensure_missing_authors_declared(
    final_payload: dict[str, Any],
    packets: list[EvidencePacket],
    answer: StudyAnswer,
    mode: StudyMode,
) -> dict[str, Any]:
    """对比模式下，缺失作者必须出现在 warnings（缺失作者声明）与 unresolved_issues 中。"""
    if mode != StudyMode.COMPARE:
        return final_payload
    missing = [
        key
        for key in teaching_service.missing_authors_from_packets(packets)
        if key not in final_payload.get("missing_authors", [])
    ]
    if missing:
        final_payload["missing_authors"] = [
            *final_payload.get("missing_authors", []),
            *missing,
        ]
    warnings = list(final_payload.get("warnings") or [])
    for key in final_payload.get("missing_authors") or []:
        message = f"missing_author:{key}"
        if message not in warnings:
            warnings.append(message)
    final_payload["warnings"] = warnings
    return final_payload


def _answer_text(answer: StudyAnswer) -> str:
    parts = [claim.text.strip() for claim in answer.claims if claim.text.strip()]
    if parts:
        return "\n".join(parts)
    if answer.general_discussion is not None:
        return answer.general_discussion.text.strip()
    return ""


def _evidence_for_prompt(state: StudyState) -> str:
    packets = _packets(state)
    items = []
    for packet in packets:
        for group in packet.groups:
            for item in group.items:
                items.append(
                    {
                        "span_id": item.span_id,
                        "work_title": item.work_title,
                        "author_key": item.author_key,
                        "section_path": item.section_path,
                        "source_role": item.source_role.value,
                        "exact_text": item.exact_text,
                    }
                )
    return json.dumps(items, ensure_ascii=False)


_MODE_PROMPT_STEM: dict[str, str] = {
    StudyMode.LOCATE.value: "locate",
    StudyMode.CLOSE_READ.value: "close_read",
    StudyMode.SOCRATIC.value: "socratic",
    StudyMode.COMPARE.value: "compare",
}


def _structured_messages(state: StudyState, *, repair: bool = False) -> list[dict[str, Any]]:
    mode = str(state.get("mode") or StudyMode.LOCATE.value)
    stem = _MODE_PROMPT_STEM.get(mode, "locate")
    system = load_prompt(f"{stem}_system")
    question = str(state.get("user_query") or "")
    context = _evidence_for_prompt(state)
    mode_context: list[str] = []
    if mode == StudyMode.SOCRATIC.value:
        if state.get("socratic_exited"):
            mode_context.append(
                "模式要求（苏格拉底）：用户已明确请求直接解释（退出苏格拉底模式），"
                "可直接给出完整参考解释；仍须以工具返回的证据为准。"
            )
        else:
            level = int(state.get("hint_level") or 0)
            mode_context.append(
                f"模式要求（苏格拉底）：当前 hint_level={level}，只能按该级别提示，"
                "不得提前给出更高层级的完整解释。"
            )
    elif mode == StudyMode.CLOSE_READ.value:
        if state.get("next_passage_available", True):
            mode_context.append(
                "模式要求（逐句精读）：按输出顺序解释当前段；用户确认后再进入后续段落，"
                "不得自行续编后续原文。"
            )
        else:
            mode_context.append(
                "模式要求（逐句精读）：当前段落之后没有后续原文，不得续编或生成“下一段”的"
                "原文；如用户要求继续，必须明确说明没有后续原文。"
            )
    elif mode == StudyMode.COMPARE.value:
        mode_context.append(
            "模式要求（跨作者对比）：按作者分组给出 Claim，per_author 的 author_key 必须"
            "属于点名作者；综合使用 frame=comparison/synthesis 且 claim_type=ai_interpretation；"
            "缺失作者必须在 unresolved_issues 中明确声明，不得借用他人证据。"
        )
    if mode_context:
        context = context + "\n\n" + "\n".join(mode_context)
    if state.get("discussion_requested") or state.get("discussion_mode"):
        context = (
            context
            + "\n\n模式要求：用户显式选择了一般性讨论。最终 StudyAnswer 必须设置 "
            "discussion_mode=true，并在 general_discussion 中提供 text 与 disclaimer；"
            "claims 必须为空，不得引用任何 span，不得包含 textual_fact。"
        )
    if state.get("expand_retrieval"):
        question = (
            question
            + "\n（用户选择扩大检索：请换用更宽泛或不同的检索词/策略，不要重复同一查询；"
            "仍须以工具返回的证据为准。）"
        )
    if repair:
        errors = state.get("validation_details") or state.get("validation_errors") or []
        context = (
            context
            + "\n\n上一次回答未通过校验，请修正后重新输出完整 StudyAnswer JSON。错误：\n"
            + json.dumps(errors, ensure_ascii=False)
            + "\n上一次回答：\n"
            + json.dumps(state.get("answer") or state.get("draft_raw") or "", ensure_ascii=False)
        )
        template = "study_repair_user"
    else:
        template = "study_answer_user"
    user = render_prompt(template, question=question, context=context)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


# 【结构化调用助手】强制不带工具（tools=[]），只让模型专心按 response_schema 输出 JSON，用于起草和修复阶段。
async def _call_structured_model(
    runtime: GraphRuntime,
    state: StudyState,
    *,
    phase: str,
    repair: bool = False,
) -> tuple[StudyAnswer | None, str]:
    """调用模型生成 StudyAnswer；失败返回 (None, 错误说明)。"""
    messages = _structured_messages(state, repair=repair)
    step = int(state.get("retry_count") or 0)
    runtime.emitter.emit(
        "model.started",
        {"step": step, "phase": phase},
        dedupe_key=f"model.started:{phase}:{step}",
    )
    try:
        response = await runtime.gateway.complete(
            ModelRequest(
                messages=messages,
                tools=[],
                response_schema=output_service.study_answer_schema(),
            )
        )
    except GatewayError as exc:
        return None, exc.code
    runtime.emitter.emit(
        "model.completed",
        {
            "step": step,
            "phase": phase,
            "usage": response.usage,
            "finish_reason": response.finish_reason,
        },
        dedupe_key=f"model.completed:{phase}:{step}",
    )
    content = str(response.assistant_message.get("content") or "")
    try:
        return output_service.parse_study_answer(content), content
    except output_service.StudyAnswerFormatError:
        return None, content


def _make_nodes(runtime: GraphRuntime) -> dict[str, Any]:
    settings = runtime.settings

    # 【节点 1：意图分类】用确定性规则（就是代码判断，不额外花一次 LLM 调用）判定意图。
    # 特别是 discussion_mode 只认服务端确认的 client_context.discussion_mode，模型自己在文本里说想闲聊不算数。
    async def classify_intent(state: StudyState) -> dict[str, Any]:
        mode = str(state.get("mode") or StudyMode.LOCATE.value)
        client_context = state.get("client_context") or {}
        intent = mode
        if client_context.get("discussion_mode"):
            intent = "general_discussion_request"
        update: dict[str, Any] = {
            "intent": intent,
            "discussion_mode": bool(client_context.get("discussion_mode")),
            "discussion_requested": bool(client_context.get("discussion_mode")),
            "expand_retrieval": bool(client_context.get("expand_retrieval")),
        }
        if intent != "general_discussion_request":
            anchor = (
                ReadingAnchor.model_validate(state["anchor"]) if state.get("anchor") else None
            )
            scope = BookScope.model_validate(state.get("scope") or {})
            with _session() as session:
                derived = teaching_service.teaching_context_for_run(
                    session,
                    mode=StudyMode(mode),
                    query=str(state.get("user_query") or ""),
                    anchor=anchor,
                    scope=scope,
                    session_id=str(state.get("session_id") or ""),
                    client_context=dict(client_context),
                    run_id=str(state.get("run_id") or ""),
                )
            if "hint_level" in derived:
                update["hint_level"] = derived["hint_level"]
            if "socratic_exited" in derived:
                update["socratic_exited"] = derived["socratic_exited"]
            if "continuation_requested" in derived:
                update["continuation_requested"] = derived["continuation_requested"]
            if "next_passage_available" in derived:
                update["next_passage_available"] = derived["next_passage_available"]
                update["next_block_id"] = derived.get("next_block_id")
            if "requested_authors" in derived:
                update["requested_authors"] = derived["requested_authors"]
        return update

    async def resolve_context(state: StudyState) -> dict[str, Any]:
        anchor_dict = state.get("anchor")
        anchor = ReadingAnchor.model_validate(anchor_dict) if anchor_dict else None
        with _session() as session:
            try:
                resolved = context_service.resolve_reading_context(session, anchor=anchor)
            except ServiceError as exc:
                candidates = list((exc.details or {}).get("candidates") or [])
                missing = list((exc.details or {}).get("missing") or ["anchor"])
                return {
                    "context_failed": True,
                    "context_candidates": candidates,
                    "missing": missing,
                    "anchor": None,
                }
        resolved_anchor = resolved.resolved_anchor
        return {
            "context_failed": False,
            "anchor": resolved_anchor.model_dump(mode="json") if resolved_anchor else None,
            "scope": resolved.resolved_scope.model_dump(mode="json")
            if resolved_anchor is not None
            else state.get("scope") or {},
            "context_candidates": [c.model_dump(mode="json") for c in resolved.candidates],
        }

    # 【节点：向用户提问并挂起图】interrupt(info) 会抛出特殊控制流暂停图执行，把 info 保存到 checkpoint。
    # 【核心机制】外部调 resume(Command(resume=用户选择)) 后，LangGraph 会从 ask_user 函数第一行重新执行，
    # 这次 interrupt(info) 不再暂停而是直接返回用户传进来的值——所以 interrupt 之前的代码必须可重入、无副作用或副作用幂等。
    async def ask_user(state: StudyState) -> dict[str, Any]:
        prompt_text = (
            "请选择要对比的作者。"
            if state.get("mode") == StudyMode.COMPARE.value
            else "请选择要使用的阅读位置。"
        )
        info = InterruptInfo(
            kind="ask_user",
            proposal_id=None,
            candidates=list(state.get("context_candidates") or []),
            missing=list(state.get("missing") or []),
            prompt=prompt_text,
        ).model_dump(mode="json")
        runtime.emitter.emit(
            "run.awaiting_confirmation",
            {
                "kind": info["kind"],
                "proposal_id": None,
                "candidates": info["candidates"],
                "missing": info["missing"],
            },
            dedupe_key=f"run.awaiting_confirmation:{runtime.run_id}:ask_user",
        )
        resume_value = interrupt(info)
        # resume API 传 {"decision": "select", "selected_choice": ...}；兼容裸字符串恢复值
        if isinstance(resume_value, dict):
            selected = str(resume_value.get("selected_choice") or "")
        else:
            selected = str(resume_value or "")
        candidates = list(info["candidates"] or [])
        candidate = next(
            (
                item
                for item in candidates
                if selected
                and (item.get("block_id") or item.get("document_id"))
                and selected in {item.get("block_id"), item.get("document_id")}
            ),
            None,
        )
        if candidate is None and selected:
            candidate = next(
                (item for item in candidates if item.get("author_key") == selected),
                None,
            )
        if candidate is None:
            return {
                "context_failed": True,
                "missing": list(state.get("missing") or ["anchor"]),
                "anchor": state.get("anchor") if state.get("mode") == StudyMode.COMPARE.value else None,
                "resumed_choice": selected,
            }
        if candidate.get("author_key") and not (
            candidate.get("block_id") or candidate.get("document_id")
        ):
            # 作者消歧候选：把真实 author_key 写回 scope，绝不写入字段名本身
            scope = BookScope.model_validate(state.get("scope") or {})
            key = str(candidate["author_key"])
            if key not in scope.author_keys:
                scope.author_keys = [*scope.author_keys, key]
            return {
                "context_failed": False,
                "missing": [],
                "scope": scope.model_dump(mode="json"),
                "requested_authors": list(scope.author_keys),
                "resumed_choice": selected,
            }
        with _session() as session:
            try:
                if candidate.get("block_id"):
                    resolved = context_service.resolve_reading_context(
                        session,
                        anchor=ReadingAnchor(
                            work_id=str(candidate.get("work_id") or ""),
                            edition_id=str(candidate.get("edition_id") or ""),
                            document_id=str(candidate.get("document_id") or ""),
                            section_id=str(candidate.get("section_id") or ""),
                            block_id=str(candidate["block_id"]),
                        ),
                    )
                else:
                    resolved = context_service.resolve_reading_context(
                        session, document_id=str(candidate.get("document_id") or "")
                    )
            except ServiceError:
                return {
                    "context_failed": True,
                    "missing": ["anchor"],
                    "anchor": None,
                    "resumed_choice": selected,
                }
        anchor = resolved.resolved_anchor
        if anchor is None:
            return {
                "context_failed": True,
                "missing": ["anchor"],
                "anchor": None,
                "resumed_choice": selected,
            }
        return {
            "context_failed": False,
            "anchor": anchor.model_dump(mode="json"),
            "resumed_choice": selected,
        }

    async def load_learner_context(state: StudyState) -> dict[str, Any]:
        try:
            with _session() as session:
                anchor = state.get("anchor") or {}
                document_id = anchor.get("document_id") if isinstance(anchor, dict) else None
                scope = state.get("scope") or {}
                work_id = (
                    books_repo.work_id_for_document(session, document_id)
                    if document_id
                    else None
                )
                if work_id is None:
                    work_ids = scope.get("work_ids") if isinstance(scope, dict) else None
                    work_id = work_ids[0] if work_ids else None
                memories = memory_service.recall_for_context(
                    session, work_id=work_id, limit=8
                )
            return {"learner_context": {"memories": memories, "limit": 8}}
        except Exception:  # noqa: BLE001 - 读取失败 → 空 dict，不阻断
            logger.warning("load_learner_context 读取失败，使用空上下文")
            return {"learner_context": {}}

    async def resolve_scope(state: StudyState) -> dict[str, Any]:
        mode = str(state.get("mode") or StudyMode.LOCATE.value)
        scope = BookScope.model_validate(state.get("scope") or {})
        requested = list(scope.author_keys or [])
        if mode == StudyMode.COMPARE.value and not requested:
            # 14.5：compare 未点名作者不得猜测，返回 CONTEXT_REQUIRED 及可选作者列表。
            with _session() as session:
                authors = teaching_service.available_authors(session)
            candidates = [
                {
                    "work_id": None,
                    "work_title": None,
                    "document_id": None,
                    "section_id": None,
                    "block_id": None,
                    "section_path": [],
                    "author_key": item["author_key"],
                    "author_name": item["author_name"],
                }
                for item in authors
            ]
            return {
                "context_failed": True,
                "context_candidates": candidates,
                "missing": ["author_keys"],
                "requested_authors": [],
                "missing_authors": [],
            }
        if not requested:
            return {
                "requested_authors": [],
                "missing_authors": [],
                "context_failed": False,
                "missing": [],
            }
        with _session() as session:
            packet = evidence_service.build_evidence_packet(
                session,
                span_ids=[],
                scope=scope,
                missing_author_keys=requested,
            )
            missing = list(packet.missing_authors)
        return {
            "requested_authors": requested,
            "missing_authors": missing,
            "context_failed": False,
            "missing": [],
        }

    # 【宏观图与微观 Loop 的嵌套】这个节点内部才真正跑前面讲的 AgentLoop（模型<->工具多轮取证）。
    # 如果 Loop 提前失败/取消/缺上下文（loop_outcome 非空），后面的证据门禁和起草都跳过，直接进终态收尾。
    async def run_agent_loop(state: StudyState) -> dict[str, Any]:
        if runtime.gateway is None:
            return {
                "loop_outcome": {
                    "status": "failed",
                    "error_code": "PROVIDER_UNAVAILABLE",
                    "error_details": {},
                    "evidence_span_ids": list(state.get("evidence") or []),
                    "steps": 0,
                    "usage": {},
                    "exhausted_strategies": list(state.get("exhausted_strategies") or []),
                }
            }
        anchor = (
            ReadingAnchor.model_validate(state["anchor"]) if state.get("anchor") else None
        )
        scope = BookScope.model_validate(state.get("scope") or {})
        if (
            state.get("mode") == StudyMode.CLOSE_READ.value
            and state.get("continuation_requested")
            and not state.get("next_passage_available", True)
            and not state.get("discussion_requested")
            and not state.get("discussion_mode")
        ):
            return {
                "loop_outcome": {
                    "status": "needs_user_input",
                    "error_code": "NO_EVIDENCE",
                    "error_details": {"reason": "continuation_not_available"},
                    "evidence_span_ids": list(state.get("evidence") or []),
                    "steps": 0,
                    "usage": {},
                    "exhausted_strategies": list(state.get("exhausted_strategies") or []),
                }
            }
        history = list(state.get("history") or [])
        if state.get("refine_count"):
            history.append(
                {
                    "role": "user",
                    "content": "上一轮检索未获得证据；请换用尚未试尽的检索策略或更短关键词重试。",
                }
            )
        request = AgentLoopRequest(
            question=str(state.get("user_query") or ""),
            mode=StudyMode(str(state.get("mode") or StudyMode.LOCATE.value)),
            anchor=anchor,
            scope=scope,
            history=history,
            session_id=runtime.session_id,
            exhausted_strategies=list(state.get("exhausted_strategies") or []),
            discussion_mode=bool(state.get("discussion_requested") or state.get("discussion_mode")),
            expand_retrieval=bool(state.get("expand_retrieval")),
            hint_level=(
                int(state.get("hint_level") or 0)
                if state.get("mode") == StudyMode.SOCRATIC.value
                else None
            ),
            socratic_exited=bool(state.get("socratic_exited")),
            continuation_requested=bool(state.get("continuation_requested")),
            next_passage_available=bool(state.get("next_passage_available", True)),
            requested_authors=list(state.get("requested_authors") or []),
            learner_memory=list((state.get("learner_context") or {}).get("memories") or []),
        )
        runtime_obj = ToolRuntime(settings=settings, event_sink=runtime.emitter.emit)
        loop = AgentLoop(
            model=runtime.gateway,
            tools=runtime_obj,
            emitter=runtime.emitter,  # type: ignore[arg-type]
            settings=settings,
            run_id=runtime.run_id,
            session_id=runtime.session_id,
            cancel_token=runtime.cancel_token,
        )
        try:
            result = await loop.run(request)
        finally:
            runtime_obj.close()
        evidence_ids = list(result.evidence_span_ids)
        exhausted = list(result.exhausted_strategies)
        # M17 修复（Gate C 一致性）：Loop 内 `propose_memory_write` 产生的提案 ID 必须透传，
        # 否则图路径会静默丢弃 pending 提案并直接 completed，与直接 Loop 行为不一致。
        proposal_ids = list(result.memory_proposal_ids or [])
        if result.status != "draft":
            return {
                "loop_outcome": {
                    "status": result.status,
                    "error_code": result.error_code,
                    "error_details": dict(result.error_details),
                    "evidence_span_ids": evidence_ids,
                    "steps": result.steps,
                    "usage": dict(result.usage),
                    "exhausted_strategies": exhausted,
                    "memory_proposal_ids": proposal_ids,
                },
                "memory_proposal_ids": proposal_ids,
                "evidence": evidence_ids,
                "loop_steps": result.steps,
                "loop_usage": dict(result.usage),
                "exhausted_strategies": exhausted,
            }
        return {
            "agent_draft": dict(result.message or {}),
            "draft_raw": str((result.message or {}).get("content") or ""),
            "evidence": evidence_ids,
            "loop_steps": result.steps,
            "loop_usage": dict(result.usage),
            "exhausted_strategies": exhausted,
            "memory_proposal_ids": proposal_ids,
            "loop_outcome": None,
        }

    # 【节点：汇总证据包】按本次收集到的 span_id 回数据库构建 EvidencePacket（按作者分组、算 coverage）。
    # 若发现 Span 哈希校验不过，立刻写 loop_outcome 失败并终止，绝不带着被篡改的原文往下走。
    async def collect_evidence(state: StudyState) -> dict[str, Any]:
        span_ids = list(state.get("evidence") or [])
        scope = BookScope.model_validate(state.get("scope") or {})
        anchor = (
            ReadingAnchor.model_validate(state["anchor"]) if state.get("anchor") else None
        )
        with _session() as session:
            try:
                packet = evidence_service.build_evidence_packet(
                    session,
                    span_ids=span_ids,
                    scope=scope,
                    anchor=anchor,
                    missing_author_keys=list((state.get("scope") or {}).get("author_keys") or []),
                )
            except ServiceError:
                return {
                    "loop_outcome": {
                        "status": "failed",
                        "error_code": "SPAN_INTEGRITY_ERROR",
                        "error_details": {"span_ids": span_ids},
                        "evidence_span_ids": span_ids,
                        "steps": int(state.get("loop_steps") or 0),
                        "usage": dict(state.get("loop_usage") or {}),
                        "exhausted_strategies": list(state.get("exhausted_strategies") or []),
                    }
                }
        packets = [packet.model_dump(mode="json")]
        return {"evidence_packets": packets}

    async def run_evidence_gate(state: StudyState) -> dict[str, Any]:
        return evidence_gate(state)

    # 【补检索循环 refine】和后面的“修答案循环 repair”区分开：refine 解决的是“没检索到证据”（refine_count+1），
    # 回到 run_agent_loop 重新取证，并在提示里提醒换检索策略（exhausted_strategies 保证已失败的检索方式不会原样再试）。
    async def refine_retrieval(state: StudyState) -> dict[str, Any]:
        return {"refine_count": int(state.get("refine_count") or 0) + 1}

    # 【结构化起草】先白捡一次：如果 Loop 最后那段话本身已经是合法 StudyAnswer JSON，直接 parse 成功省掉一次模型调用！
    # 只有当 Loop 输出的是自然语言散文时，才再调一次模型（_call_structured_model）把内容改写成 StudyAnswer JSON。
    async def draft_structured_answer(state: StudyState) -> dict[str, Any]:
        draft = state.get("agent_draft") or {}
        raw = str(draft.get("content") or "")
        if raw:
            try:
                answer = output_service.parse_study_answer(raw)
                return {"answer": answer.model_dump(mode="json"), "draft_raw": raw}
            except output_service.StudyAnswerFormatError:
                pass
        answer, content = await _call_structured_model(
            runtime, state, phase="draft_structured_answer"
        )
        if answer is None and content in {
            "PROVIDER_UNAVAILABLE",
            "TIMEOUT",
            "INTERNAL_ERROR",
            "INVALID_ARGUMENTS",
        }:
            return {
                "loop_outcome": {
                    "status": "failed",
                    "error_code": content,
                    "error_details": {},
                    "evidence_span_ids": list(state.get("evidence") or []),
                    "steps": int(state.get("loop_steps") or 0),
                    "usage": dict(state.get("loop_usage") or {}),
                    "exhausted_strategies": list(state.get("exhausted_strategies") or []),
                }
            }
        return {
            "answer": answer.model_dump(mode="json") if answer is not None else None,
            "draft_raw": content,
        }

    # 【确定性校验】validate_answer 是纯函数（不花 token、不调模型）：查 Pydantic 结构之外的证据白名单、作者归属、
    # 教学模式防泄露、版本冲突等规则，产出 validation_errors 和 unfixable（是否不可修复）。
    async def validate_answer_node(state: StudyState) -> dict[str, Any]:
        attempt = int(state.get("retry_count") or 0) + 1
        answer_dict = state.get("answer")
        packets = _packets(state)
        if answer_dict is None:
            details = [
                {
                    "code": "answer_not_json",
                    "message": "模型最终消息不是合法 StudyAnswer JSON。",
                    "fixable": True,
                    "claim_index": None,
                    "span_ids": [],
                }
            ]
            errors = ["answer_not_json"]
            unfixable = False
        else:
            answer = StudyAnswer.model_validate(answer_dict)
            referenced: list[str] = []
            for claim in answer.claims:
                for span_id in claim.evidence_span_ids:
                    if span_id not in referenced:
                        referenced.append(span_id)
            with _session() as session:
                inspection = citation_renderer.inspect_spans(session, referenced)
            validation = output_service.validate_answer(
                answer,
                evidence_packets=packets,
                mode=StudyMode(str(state.get("mode") or StudyMode.LOCATE.value)),
                span_integrity=inspection.integrity,
                known_span_ids=inspection.known_span_ids,
                discussion_requested=bool(state.get("discussion_requested")),
                teaching_context=teaching_service.validation_context_from(
                    _teaching_context(state, StudyMode(str(state.get("mode") or StudyMode.LOCATE.value)))
                ),
            )
            details = [error.model_dump(mode="json") for error in validation.errors]
            errors = [error.code for error in validation.errors]
            unfixable = any(not error.fixable for error in validation.errors)
        if errors:
            runtime.emitter.emit(
                "answer.validation_failed",
                {"attempt": attempt, "errors": errors},
                dedupe_key=f"answer.validation_failed:{attempt}",
            )
        return {
            "validation_errors": errors,
            "validation_details": details,
            "unfixable": unfixable,
        }

    # 【修复循环 repair】把上一次的错误原因和草稿一起喂回模型让它重新输出 JSON，retry_count+1。
    # 【面试批判点】_call_structured_model 里 tools=[]，所以 repair 阶段不能再调 read_span 补读新证据；
    # 如果失败原因是“引用了库内存在但本次没读过的 Span”，模型只能改引已有证据或删掉该 Claim，不能真的去补 read_span。
    async def repair_answer(state: StudyState) -> dict[str, Any]:
        answer, content = await _call_structured_model(
            runtime, state, phase="repair_answer", repair=True
        )
        if answer is None and content in {
            "PROVIDER_UNAVAILABLE",
            "TIMEOUT",
            "INTERNAL_ERROR",
            "INVALID_ARGUMENTS",
        }:
            return {
                "loop_outcome": {
                    "status": "failed",
                    "error_code": content,
                    "error_details": {},
                    "evidence_span_ids": list(state.get("evidence") or []),
                    "steps": int(state.get("loop_steps") or 0),
                    "usage": dict(state.get("loop_usage") or {}),
                    "exhausted_strategies": list(state.get("exhausted_strategies") or []),
                }
            }
        return {
            "answer": answer.model_dump(mode="json") if answer is not None else None,
            "draft_raw": content,
            "retry_count": int(state.get("retry_count") or 0) + 1,
        }

    # 【组装最终交付】渲染 citations（引文卡片）、按教学模式组装 teaching 字段与 final_payload，并发送 answer.ready(validated=True)。
    # 走到这里的答案是经过 validate_answer 全绿验证的，和 Loop 直接出来的草稿有本质区别。
    async def apply_teaching_policy(state: StudyState) -> dict[str, Any]:
        answer = StudyAnswer.model_validate(state["answer"])
        packets = _packets(state)
        referenced: list[str] = []
        for claim in answer.claims:
            for span_id in claim.evidence_span_ids:
                if span_id not in referenced:
                    referenced.append(span_id)
        with _session() as session:
            citations = citation_renderer.render_citations(session, referenced)
            citations_json = [citation.model_dump(mode="json") for citation in citations]
            citations_evidence = []
            if referenced:
                scope = BookScope.model_validate(state.get("scope") or {})
                citations_evidence = [
                    item.model_dump(mode="json")
                    for group in evidence_service.build_evidence_packet(
                        session, span_ids=referenced, scope=scope
                    ).groups
                    for item in group.items
                ]
        mode = StudyMode(str(state.get("mode") or StudyMode.LOCATE.value))
        teaching = None
        if not answer.discussion_mode and answer.general_discussion is None:
            teaching = teaching_service.build_teaching(
                mode,
                hint_level=int(state.get("hint_level") or 0),
                socratic_exited=bool(state.get("socratic_exited")),
                close_read_next_available=bool(state.get("next_passage_available", True)),
                requested_authors=list(state.get("requested_authors") or []),
                missing_authors=teaching_service.missing_authors_from_packets(packets),
            )
        final_payload = output_service.build_final_payload(
            run_id=runtime.run_id,
            answer=answer,
            evidence_packets=packets,
            mode=mode,
            citations=citations_json,
            teaching=teaching,
        )
        if not answer.discussion_mode and answer.general_discussion is None:
            final_payload = _ensure_missing_authors_declared(final_payload, packets, answer, mode)
        if final_payload.get("discussion_mode"):
            citations_json = []
            citations_evidence = []
            final_payload["citations"] = []
        attempt = int(state.get("retry_count") or 0)
        runtime.emitter.emit(
            "answer.ready",
            {
                "status": final_payload["status"],
                "answer_status": final_payload["status"],
                "validated": True,
                "citation_count": len(citations_json),
            },
            dedupe_key=f"answer.ready:attempt_{attempt}",
        )
        return {
            "final_payload": final_payload,
            "answer_text": _answer_text(answer),
            "validated_answer": True,
            "citations_evidence": citations_evidence,
            "answer": answer.model_dump(mode="json"),
            "teaching": final_payload.get("teaching"),
        }

    # 【记忆提案兜底】Loop 里模型已主动调过 propose_memory_write 就优先用；否则如果用户明确说了“保存/记住”等关键词，
    # 用确定性 ID（proposal_{run_id}_1）幂等创建 pending 提案。确定性 ID 保证图重放时不会插出两条一样的提案。
    async def maybe_propose_memory(state: StudyState) -> dict[str, Any]:
        # M17 修复：Loop 内 `propose_memory_write` 已写入的 pending 提案优先进入确认中断，
        # 不得再被下面的 open_question 规则提案覆盖/忽略。
        tool_proposals = list(state.get("memory_proposal_ids") or [])
        if tool_proposals:
            proposal_id = tool_proposals[0]
            with _session() as session:
                proposal = study_repo.get_memory_proposal(session, proposal_id)
                memory_type = proposal.memory_type if proposal is not None else "learner_note"
            info = InterruptInfo(
                kind="await_confirmation",
                proposal_id=proposal_id,
                prompt="请确认是否保存该记忆提案。",
            ).model_dump(mode="json")
            return {"memory_proposal_ids": tool_proposals, "interrupt": info}
        if not _save_memory_requested(state):
            return {"memory_proposal_ids": [], "interrupt": None}
        answer_dict = state.get("answer") or {}
        answer = StudyAnswer.model_validate(answer_dict)
        whitelist = {
            item.span_id
            for packet in _packets(state)
            for group in packet.groups
            for item in group.items
        }
        evidence = [
            span_id
            for claim in answer.claims
            for span_id in claim.evidence_span_ids
            if span_id in whitelist
        ]
        evidence = list(dict.fromkeys(evidence))
        proposal_id = f"proposal_{runtime.run_id}_1"
        payload = {
            "question": str(state.get("user_query") or ""),
            "summary": state.get("answer_text") or "",
        }
        with _session() as session:
            anchor = state.get("anchor") or {}
            document_id = anchor.get("document_id") if isinstance(anchor, dict) else None
            work_id = (
                books_repo.work_id_for_document(session, document_id)
                if document_id
                else None
            )
            if work_id is None:
                scope = state.get("scope") or {}
                work_ids = scope.get("work_ids") if isinstance(scope, dict) else None
                work_id = work_ids[0] if work_ids else None
            existing = study_repo.get_memory_proposal(session, proposal_id)
            if existing is not None:
                # 确定性 ID 已被 Loop 的 propose_memory_write 占用（(run_id, 1)）：沿用该提案，
                # 不覆盖其 payload（重放幂等，D70）。
                row = existing
            else:
                row = study_repo.upsert_memory_proposal(
                    session,
                    proposal_id=proposal_id,
                    run_id=runtime.run_id,
                    memory_type="open_question",
                    payload=payload,
                    evidence=evidence,
                    scope_work_id=work_id,
                    scope_document_id=document_id,
                )
            session.commit()
            memory_type = row.memory_type
        runtime.emitter.emit(
            "memory.proposed",
            {"proposal_id": proposal_id, "memory_type": memory_type, "status": "pending"},
            dedupe_key=f"memory.proposed:{proposal_id}",
        )
        info = InterruptInfo(
            kind="await_confirmation",
            proposal_id=proposal_id,
            prompt="请确认是否保存该记忆提案。",
        ).model_dump(mode="json")
        return {"memory_proposal_ids": [proposal_id], "interrupt": info}

    # 【节点：等待用户审批记忆】同样用 interrupt 挂起。恢复后根据 decision 执行：
    # approve（批准）/ edit_approve（改后批准）/ reject（拒绝）。
    # run.awaiting_confirmation 事件带固定 dedupe_key，防止节点从头重放时重复发事件。
    async def await_confirmation(state: StudyState) -> dict[str, Any]:
        info = state.get("interrupt") or InterruptInfo(
            kind="await_confirmation",
            proposal_id=(state.get("memory_proposal_ids") or [None])[0],
            prompt="请确认是否保存该记忆提案。",
        ).model_dump(mode="json")
        runtime.emitter.emit(
            "run.awaiting_confirmation",
            {
                "kind": info["kind"],
                "proposal_id": info.get("proposal_id"),
                "candidates": info.get("candidates") or [],
                "missing": info.get("missing") or [],
            },
            dedupe_key=f"run.awaiting_confirmation:{info.get('proposal_id')}",
        )
        resume_value = interrupt(info)
        decision = ""
        edited_payload = None
        if isinstance(resume_value, dict):
            decision = str(resume_value.get("decision") or "")
            edited_payload = resume_value.get("edited_payload")
        else:
            decision = str(resume_value or "")
        proposal_id = info.get("proposal_id")
        final_payload = dict(state.get("final_payload") or {})
        warnings = list(final_payload.get("warnings") or [])
        if decision == "reject":
            if "用户拒绝了记忆提案。" not in warnings:
                warnings.append("用户拒绝了记忆提案。")
            final_payload["memory_proposals"] = [
                {"proposal_id": proposal_id, "status": "rejected"}
            ]
        else:
            final_payload["memory_proposals"] = [
                {"proposal_id": proposal_id, "status": "approved"}
            ]
        final_payload["warnings"] = warnings
        final_payload["resumed_decision"] = decision
        if proposal_id:
            with _session() as session:
                proposal = study_repo.get_memory_proposal(session, str(proposal_id))
                if proposal is not None:
                    if decision == "reject":
                        memory_service.reject_proposal(session, str(proposal_id))
                    elif decision in {"approve", "edit_approve"}:
                        # M17：与直接 Loop 同一口径——edit_approve 整包替换并校验 payload，
                        # 批准时 upsert concepts（memory_service 统一负责）。
                        memory_service.approve_proposal(
                            session,
                            str(proposal_id),
                            edited_payload=edited_payload if decision == "edit_approve" else None,
                        )
                    session.commit()
        return {"final_payload": final_payload}

    async def checkpoint(state: StudyState) -> dict[str, Any]:  # noqa: ARG001
        return {}

    async def insufficient_evidence(state: StudyState) -> dict[str, Any]:
        packets = _packets(state)
        mode = StudyMode(str(state.get("mode") or StudyMode.LOCATE.value))
        answer = StudyAnswer(status=AnswerStatus.INSUFFICIENT_EVIDENCE)
        warnings = ["NO_EVIDENCE"]
        final_payload = output_service.build_final_payload(
            run_id=runtime.run_id,
            answer=answer,
            evidence_packets=packets,
            mode=mode,
            citations=[],
            warnings=warnings,
            teaching=_teaching_for_abstain(state, mode, packets),
        )
        final_payload = _ensure_missing_authors_declared(final_payload, packets, answer, mode)
        runtime.emitter.emit(
            "answer.ready",
            {
                "status": final_payload["status"],
                "answer_status": final_payload["status"],
                "validated": True,
                "citation_count": 0,
            },
            dedupe_key="answer.ready:insufficient_evidence",
        )
        return {
            "final_payload": final_payload,
            "answer_text": "未在当前书库中找到足够依据。",
            "validated_answer": True,
            "answer": answer.model_dump(mode="json"),
            "citations_evidence": [],
        }

    # 【诚实兜底】哈希/Span 损坏走 terminal_error_code -> 最终映射为 Run failed；
    # 其他证据不足/修复耗尽的情况不硬编答案，而是转成 insufficient_evidence（礼貌拒答并说明缺什么）。
    async def failed_or_abstain(state: StudyState) -> dict[str, Any]:
        details = state.get("validation_details") or []
        codes = [str(item.get("code")) for item in details]
        if "span_integrity_error" in codes:
            return {"terminal_error_code": "SPAN_INTEGRITY_ERROR"}
        if any(
            item.get("code") == "unknown_span" and item.get("fixable") is False
            for item in details
        ):
            return {"terminal_error_code": "SPAN_NOT_FOUND"}
        packets = _packets(state)
        mode = StudyMode(str(state.get("mode") or StudyMode.LOCATE.value))
        answer = StudyAnswer(
            status=AnswerStatus.INSUFFICIENT_EVIDENCE,
            unresolved_issues=list(codes),
        )
        final_payload = output_service.build_final_payload(
            run_id=runtime.run_id,
            answer=answer,
            evidence_packets=packets,
            mode=mode,
            citations=[],
            warnings=list(codes) or ["answer_validation_failed"],
            teaching=_teaching_for_abstain(state, mode, packets),
        )
        final_payload = _ensure_missing_authors_declared(final_payload, packets, answer, mode)
        runtime.emitter.emit(
            "answer.ready",
            {
                "status": final_payload["status"],
                "answer_status": final_payload["status"],
                "validated": True,
                "citation_count": 0,
            },
            dedupe_key="answer.ready:failed_or_abstain",
        )
        return {
            "final_payload": final_payload,
            "answer_text": "未能在通过校验的前提下给出回答。",
            "validated_answer": True,
            "answer": answer.model_dump(mode="json"),
            "citations_evidence": [],
        }

    return {
        "classify_intent": classify_intent,
        "resolve_context": resolve_context,
        "ask_user": ask_user,
        "load_learner_context": load_learner_context,
        "resolve_scope": resolve_scope,
        "run_agent_loop": run_agent_loop,
        "collect_evidence": collect_evidence,
        "evidence_gate": run_evidence_gate,
        "refine_retrieval": refine_retrieval,
        "draft_structured_answer": draft_structured_answer,
        "validate_answer": validate_answer_node,
        "repair_answer": repair_answer,
        "apply_teaching_policy": apply_teaching_policy,
        "maybe_propose_memory": maybe_propose_memory,
        "await_confirmation": await_confirmation,
        "checkpoint": checkpoint,
        "insufficient_evidence": insufficient_evidence,
        "failed_or_abstain": failed_or_abstain,
    }


# ---------------------------------------------------------------------------
# 图构造
# ---------------------------------------------------------------------------


# 【可观测性】给每个节点包一层装饰器：记录节点开始/结束/状态写入 graph_trace.jsonl（独立文件），
# 写 trace 失败只打 warning 绝不影响主流程。注意 graph_trace 不进 agent_events 表，避免污染前端事件流。
def _traced(name: str, fn: Any, runtime: GraphRuntime) -> Any:
    async def wrapper(state: StudyState) -> dict[str, Any]:
        attempt = int(state.get("retry_count") or 0)
        runtime.trace.write(node=name, event="graph.node.start", attempt=attempt, status="ok")
        started = time.monotonic()
        try:
            update = await fn(state)
        except GraphInterrupt:
            runtime.trace.write(
                node=name,
                event="graph.node.interrupt",
                attempt=attempt,
                status="interrupted",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        except Exception as exc:  # noqa: BLE001
            runtime.trace.write(
                node=name,
                event="graph.node.error",
                attempt=attempt,
                status="error",
                elapsed_ms=int((time.monotonic() - started) * 1000),
                error_code=type(exc).__name__,
            )
            raise
        runtime.trace.write(
            node=name,
            event="graph.node.end",
            attempt=attempt,
            status="ok",
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
        return update

    return wrapper


# 【构图总览】先 add_node 注册节点，再 add_edge 连死固定流向，用 add_conditional_edges 把上面的路由函数接上去。
# 主链路：classify_intent -> resolve_context -> load_learner_context -> resolve_scope -> run_agent_loop
# -> collect_evidence -> evidence_gate -> draft_structured_answer -> validate_answer -> apply_teaching_policy
# -> maybe_propose_memory -> [await_confirmation] -> checkpoint -> END。两条循环边：refine（回 Loop）和 repair（回校验）。
def build_study_graph(runtime: GraphRuntime) -> StateGraph:
    nodes = _make_nodes(runtime)
    max_repair = runtime.settings.agent_max_repair_attempts
    graph = StateGraph(StudyState)
    for name, fn in nodes.items():
        graph.add_node(name, _traced(name, fn, runtime))

    graph.add_edge(START, "classify_intent")
    graph.add_edge("classify_intent", "resolve_context")
    graph.add_conditional_edges(
        "resolve_context",
        after_resolve_context,
        {
            "ask_user": "ask_user",
            "load_learner_context": "load_learner_context",
        },
    )
    graph.add_conditional_edges(
        "ask_user",
        after_ask_user,
        {
            "load_learner_context": "load_learner_context",
            "insufficient_evidence": "insufficient_evidence",
        },
    )
    graph.add_edge("load_learner_context", "resolve_scope")
    graph.add_conditional_edges(
        "resolve_scope",
        after_resolve_scope,
        {"ask_user": "ask_user", "run_agent_loop": "run_agent_loop"},
    )
    graph.add_conditional_edges(
        "run_agent_loop",
        after_agent_loop,
        {"collect_evidence": "collect_evidence", END: END},
    )
    graph.add_conditional_edges(
        "collect_evidence",
        after_collect_evidence,
        {"evidence_gate": "evidence_gate", END: END},
    )
    graph.add_conditional_edges(
        "evidence_gate",
        after_evidence_gate,
        {
            "draft_structured_answer": "draft_structured_answer",
            "refine_retrieval": "refine_retrieval",
            "insufficient_evidence": "insufficient_evidence",
        },
    )
    graph.add_edge("refine_retrieval", "run_agent_loop")
    graph.add_edge("draft_structured_answer", "validate_answer")
    graph.add_conditional_edges(
        "validate_answer",
        lambda state: after_validate(state, max_repair),
        {
            "apply_teaching_policy": "apply_teaching_policy",
            "repair_answer": "repair_answer",
            "failed_or_abstain": "failed_or_abstain",
        },
    )
    graph.add_edge("repair_answer", "validate_answer")
    graph.add_edge("apply_teaching_policy", "maybe_propose_memory")
    graph.add_conditional_edges(
        "maybe_propose_memory",
        after_maybe_propose_memory,
        {"await_confirmation": "await_confirmation", "checkpoint": "checkpoint"},
    )
    graph.add_edge("await_confirmation", "checkpoint")
    graph.add_edge("checkpoint", END)
    graph.add_edge("insufficient_evidence", END)
    graph.add_edge("failed_or_abstain", END)
    return graph


# ---------------------------------------------------------------------------
# 运行器
# ---------------------------------------------------------------------------


def initial_state(
    *,
    run_id: str,
    session_id: str,
    user_query: str,
    mode: str,
    anchor: dict[str, Any] | None,
    scope: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
    client_context: dict[str, Any] | None = None,
) -> StudyState:
    client_context = client_context or {}
    return StudyState(
        run_id=run_id,
        session_id=session_id,
        user_query=user_query,
        mode=mode,
        anchor=anchor,
        scope=scope,
        history=list(history or []),
        requested_authors=list((scope or {}).get("author_keys") or []),
        evidence=[],
        learner_context={},
        agent_draft=None,
        answer=None,
        discussion_mode=bool(client_context.get("discussion_mode")),
        discussion_requested=bool(client_context.get("discussion_mode")),
        expand_retrieval=bool(client_context.get("expand_retrieval")),
        validation_errors=[],
        validation_details=[],
        unfixable=False,
        retry_count=0,
        memory_proposal_ids=[],
        final_payload=None,
        hint_level=int(client_context.get("hint_level") or 0),
        socratic_exited=bool(client_context.get("socratic_exited")),
        continuation_requested=False,
        next_passage_available=True,
        next_block_id=None,
        teaching=None,
        intent=mode,
        context_candidates=[],
        missing=[],
        context_failed=False,
        missing_authors=[],
        evidence_packets=[],
        gate_result={},
        exhausted_strategies=[],
        refine_count=0,
        loop_usage={},
        loop_steps=0,
        interrupt=None,
        loop_outcome=None,
        answer_text="",
        validated_answer=False,
        citations_evidence=[],
        save_memory=bool(client_context.get("save_memory")),
        client_context=dict(client_context),
    )


async def run_graph(
    runtime: GraphRuntime,
    *,
    state: StudyState | None = None,
    resume_value: Any = None,
) -> GraphOutcome:
    """执行或恢复图；返回中断信息或终态状态（spec 11.7）。"""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    path = runtime.settings.resolved_checkpoint_path
    path.parent.mkdir(parents=True, exist_ok=True)
    config = {"configurable": {"thread_id": runtime.run_id}}
    async with AsyncSqliteSaver.from_conn_string(str(path)) as saver:
        compiled = build_study_graph(runtime).compile(checkpointer=saver)
        if resume_value is not None:
            snapshot = await compiled.aget_state(config)
            interrupted = snapshot.interrupts[0] if snapshot.interrupts else None
            node = "await_confirmation"
            if interrupted is not None and isinstance(interrupted.value, dict):
                node = (
                    "ask_user"
                    if interrupted.value.get("kind") == "ask_user"
                    else "await_confirmation"
                )
            runtime.trace.write(node=node, event="graph.node.resume", status="ok")
            result = await compiled.ainvoke(Command(resume=resume_value), config)
        else:
            # 【断点续跑原理】首次运行传初始 state（用 to_checkpoint_state 先过一遍裁剪）；恢复时传 Command(resume=resume_value)。
            # 靠 config 里的 thread_id（这里等于 run_id）在同一个 checkpoints.db 文件里定位这个 Run 的快照，进程重启也能找回。
            result = await compiled.ainvoke(to_checkpoint_state(state or StudyState()), config)

    interrupts = result.get("__interrupt__") if isinstance(result, dict) else None
    if interrupts:
        first = interrupts[0]
        value = first.value if hasattr(first, "value") else first
        info = dict(value) if isinstance(value, dict) else {"kind": "ask_user"}
        return GraphOutcome(interrupted=True, state=dict(result), interrupt=info)
    return GraphOutcome(interrupted=False, state=dict(result))


def build_runtime(
    *,
    settings: Settings,
    gateway: Any,
    emitter: EventEmitter,
    run_id: str,
    session_id: str,
    cancel_token: CancellationToken,
) -> GraphRuntime:
    return GraphRuntime(
        settings=settings,
        gateway=gateway,
        emitter=DedupingEmitter(emitter),
        run_id=run_id,
        session_id=session_id,
        cancel_token=cancel_token,
        trace=GraphTraceWriter(settings, run_id, session_id),
    )


__all__ = [
    "DedupingEmitter",
    "GraphOutcome",
    "GraphRuntime",
    "GraphTraceWriter",
    "after_agent_loop",
    "after_ask_user",
    "after_collect_evidence",
    "after_evidence_gate",
    "after_maybe_propose_memory",
    "after_resolve_context",
    "after_resolve_scope",
    "after_validate",
    "build_runtime",
    "build_study_graph",
    "evidence_gate",
    "initial_state",
    "run_graph",
]
