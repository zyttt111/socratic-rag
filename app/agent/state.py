"""LangGraph StudyState 与中断结构（DEVELOPMENT_SPEC 11.1、11.5、11.7，v1.9）。

状态中只出现 `span_id`、坐标与结构化字段；不保存 Block 原文或 Span 切片。
`evidence_packets` 在写入 checkpoint 前由 `to_checkpoint_state` 剔除 `exact_text`。
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field


# 【小白导读】中断卡片的标准格式：kind 区分是“问用户问题（ask_user）”还是“等记忆审批（await_confirmation）”。
# 前端靠这两个字段渲染不同的弹窗/卡片，不靠猜文字。
class InterruptInfo(BaseModel):
    """`StudyRunView.interrupt`（spec 11.7）：`awaiting_confirmation` 时非空。"""

    kind: Literal["ask_user", "await_confirmation"]
    proposal_id: str | None = None
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    prompt: str = ""


# 【LangGraph 核心约定】图的“共享黑板”（状态字典）。total=False 表示键都可以缺省。
# 特别注意：LangGraph 只保留这里声明过的键！节点函数 return {'新键': ...} 若没在这里声明，会被直接丢弃。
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


# 【小白导读】深拷贝并把证据包里的 exact_text（原文切片）删掉，只留 span_id 等引用信息，原入参不被修改。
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


# 【设计意图 vs 实测真相】设计意图是 checkpoint 不存原文，所以入口处（study_graph.py:1552 的 run_graph）只调了一次本函数。
# 【代码审查发现】中间节点 collect_evidence 返回的完整 evidence_packets 仍会合并进图状态并写进 checkpoints.db
# （实测 msgpack 里能查到 exact_text）。好在下游 _packets() 恢复时只认 span_id 回数据库重切原文并校验哈希，不信快照文本。
def to_checkpoint_state(state: StudyState) -> StudyState:
    """写入 checkpoint 前的状态裁剪：不保存原文切片（spec 11.0、11.5）。"""
    copied: StudyState = dict(state)  # type: ignore[assignment]
    packets = state.get("evidence_packets") or []
    copied["evidence_packets"] = strip_evidence_text(packets)
    return copied


__all__ = ["InterruptInfo", "StudyState", "strip_evidence_text", "to_checkpoint_state"]
