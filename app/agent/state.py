"""LangGraph StudyState 与中断结构（DEVELOPMENT_SPEC 11.1、11.5、11.7，v1.9）。

状态中只出现 `span_id`、坐标与结构化字段；不保存 Block 原文或 Span 切片。
`evidence_packets` 在写入 checkpoint 前由 `to_checkpoint_state` 剔除 `exact_text`。
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field


class InterruptInfo(BaseModel):
    """`StudyRunView.interrupt`（spec 11.7）：`awaiting_confirmation` 时非空。"""

    kind: Literal["ask_user", "await_confirmation"]
    proposal_id: str | None = None
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    prompt: str = ""


class StudyState(TypedDict, total=False):
    # 11.1 既有
    run_id: str
    session_id: str
    user_query: str
    mode: str
    anchor: dict[str, Any] | None
    scope: dict[str, Any]
    requested_authors: list[str]
    evidence: list[str]  # span_id 列表
    learner_context: dict[str, Any]
    agent_draft: dict[str, Any] | None
    answer: dict[str, Any] | None
    discussion_mode: bool
    discussion_requested: bool
    expand_retrieval: bool
    validation_errors: list[str]
    retry_count: int
    memory_proposal_ids: list[str]
    final_payload: dict[str, Any] | None
    hint_level: int
    # M14（v1.13）：教学模式上下文（服务端派生）
    socratic_exited: bool
    continuation_requested: bool
    next_passage_available: bool
    next_block_id: str | None
    teaching: dict[str, Any] | None
    # 11.5 新增
    intent: str
    context_candidates: list[dict[str, Any]]
    missing_authors: list[str]
    evidence_packets: list[dict[str, Any]]
    gate_result: dict[str, Any]
    exhausted_strategies: list[str]
    refine_count: int
    loop_usage: dict[str, int | float]
    loop_steps: int
    interrupt: dict[str, Any] | None
    # 内部：Loop 非 draft 结果（cancelled/failed/needs_user_input）的转发
    loop_outcome: dict[str, Any] | None
    # 内部：最终回答文本（已验证回答的消息展示文本）
    answer_text: str
    # 内部：是否已完成（避免重复执行 checkpoint 之后的节点）
    finished: bool
    # 内部：节点间传递的辅助字段（LangGraph 会丢弃未在 schema 中声明的键）
    context_failed: bool
    missing: list[str]
    resumed_choice: str
    save_memory: bool
    client_context: dict[str, Any]
    draft_raw: str
    validation_details: list[dict[str, Any]]
    unfixable: bool
    validated_answer: bool
    citations_evidence: list[dict[str, Any]]
    terminal_error_code: str | None
    history: list[dict[str, Any]]


def strip_evidence_text(packets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """checkpoint 裁剪：剔除 `EvidenceItem.exact_text`，只保留 span_id 与元数据。"""
    out: list[dict[str, Any]] = []
    for packet in packets:
        copied = dict(packet)
        groups: list[dict[str, Any]] = []
        for group in packet.get("groups") or []:
            copied_group = dict(group)
            items: list[dict[str, Any]] = []
            for item in group.get("items") or []:
                copied_item = dict(item)
                copied_item.pop("exact_text", None)
                items.append(copied_item)
            copied_group["items"] = items
            groups.append(copied_group)
        copied["groups"] = groups
        out.append(copied)
    return out


def to_checkpoint_state(state: StudyState) -> StudyState:
    """写入 checkpoint 前的状态裁剪：不保存原文切片（spec 11.0、11.5）。"""
    copied: StudyState = dict(state)  # type: ignore[assignment]
    packets = state.get("evidence_packets") or []
    copied["evidence_packets"] = strip_evidence_text(packets)
    return copied


__all__ = ["InterruptInfo", "StudyState", "strip_evidence_text", "to_checkpoint_state"]
