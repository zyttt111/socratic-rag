"""Agent Harness 的 Pydantic 契约（DEVELOPMENT_SPEC 9.2–9.4、10.1–10.7，v1.5）。

这些模型同时是工具参数的校验来源与模型网关的输入输出形状。
厂商私有字段只能停留在 `app/harness/model_gateway.py` 的 Adapter 内。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.enums import RUN_ERROR_CODES, StudyMode
from app.domain.models import BookScope, ReadingAnchor


class ModelRequest(BaseModel):
    """网关请求（spec 9.2）。`messages` 使用统一 role 字典，不暴露厂商字段。"""

    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] = Field(default_factory=list)
    # 无工具结构化调用时由网关映射为模型原生 JSON 输出约束；校验仍由 M13 负责
    response_schema: dict[str, Any] | None = None
    model_role: Literal["reasoning", "fast", "embedding"] = "reasoning"


class ModelResponse(BaseModel):
    """网关响应（spec 9.2）。

    `assistant_message` 固定为 `{"role": "assistant", "content": str}`；
    `tool_calls` 为 `{"id": str, "name": str, "arguments": dict}`。
    """

    assistant_message: dict[str, Any]
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    finish_reason: str
    usage: dict[str, int | float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_shape(self) -> ModelResponse:
        if self.assistant_message.get("role") != "assistant":
            raise ValueError("assistant_message.role must be 'assistant'")
        for call in self.tool_calls:
            if not {"id", "name", "arguments"} <= call.keys():
                raise ValueError("tool_call requires id, name and arguments")
            if not isinstance(call["arguments"], dict):
                raise ValueError("tool_call arguments must be an object")
        return self


class ResolveContextArgs(BaseModel):
    """`resolve_reading_context` 参数（spec 10.2）。"""

    model_config = ConfigDict(extra="forbid")

    session_id: str | None = Field(default=None, min_length=1)
    anchor: ReadingAnchor | None = None


class SearchArgs(BaseModel):
    """`search_exact` / `search_semantic` 参数（spec 10.3、10.4）。"""

    model_config = ConfigDict(extra="forbid")

    scope: BookScope = Field(default_factory=BookScope)
    query: str = Field(min_length=1)
    limit: int | None = Field(default=None, ge=1, le=10)
    exclude_block_ids: list[str] | None = None


class ReadSpanArgs(BaseModel):
    """`read_span` 参数（spec 10.5）：`span_id` 或 `block_id+start+end` 二选一组合。"""

    model_config = ConfigDict(extra="forbid")

    span_id: str | None = Field(default=None, min_length=1)
    block_id: str | None = None
    start: int | None = Field(default=None, ge=0)
    end: int | None = Field(default=None, ge=0)
    source_role: str | None = None
    include_section_path: bool = True  # M8 服务总是包含章节路径；保留字段以匹配 spec

    @model_validator(mode="after")
    def _check_input_form(self) -> ReadSpanArgs:
        coords = (self.block_id, self.start, self.end)
        has_any = any(value is not None for value in coords)
        if self.span_id is not None and has_any and None in coords:
            raise ValueError("span_id 与坐标不能混合使用，坐标三者必须齐全")
        if self.span_id is None:
            if None in coords:
                raise ValueError("必须提供 span_id，或 block_id/start/end 三个坐标")
            if self.start >= self.end:
                raise ValueError("start 必须小于 end")
        return self


class ReadNeighborsArgs(BaseModel):
    """`read_neighbors` 参数（spec 10.6）。"""

    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(min_length=1)
    block_id: str = Field(min_length=1)
    before: int = Field(default=2, ge=0, le=10)
    after: int = Field(default=3, ge=0, le=10)
    include_notes: bool = True
    max_chars: int = Field(default=12000, ge=1, le=20000)


class FindConceptMentionsArgs(BaseModel):
    """`find_concept_mentions` 参数（spec 10.7）。"""

    model_config = ConfigDict(extra="forbid")

    scope: BookScope = Field(default_factory=BookScope)
    concept: str = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list, max_length=8)
    mention_kind: Literal["any", "occurrence", "definition_candidate", "qualification"] = "any"
    limit: int = Field(default=8, ge=1, le=10)


class GetLearnerMemoryArgs(BaseModel):
    """`get_learner_memory` 参数（spec 10.8，M15）。"""

    model_config = ConfigDict(extra="forbid")

    work_id: str | None = None
    concept_id: str | None = None
    include_unresolved: bool = True
    limit: int = Field(default=8, ge=1, le=20)


class ProposeMemoryWriteArgs(BaseModel):
    """`propose_memory_write` 参数（spec 10.9，M15）。"""

    model_config = ConfigDict(extra="forbid")

    memory_type: Literal["concept_card", "misconception", "open_question", "learner_note"]
    payload: dict[str, Any]
    evidence_span_ids: list[str] = Field(default_factory=list)
    reason: str = ""
    scope_work_id: str | None = None
    scope_document_id: str | None = None


class AgentLoopRequest(BaseModel):
    """一次 Agent Loop 的输入；由 M11 构造，不含 Run 持久化字段（spec 9.5）。"""

    question: str = Field(min_length=1)
    mode: StudyMode = StudyMode.LOCATE
    anchor: ReadingAnchor | None = None
    scope: BookScope = Field(default_factory=BookScope)
    history: list[dict[str, Any]] = Field(default_factory=list)
    session_id: str | None = None
    # M12：图路径 refine 时传入的已试尽检索策略（9.6 门禁不得绕过）。
    exhausted_strategies: list[str] = Field(default_factory=list)
    # M13b（v1.12）：用户显式选择的一般性讨论与扩大检索标记；只来自后端 client_context。
    discussion_mode: bool = False
    expand_retrieval: bool = False
    # M14（v1.13）：教学模式上下文；由后端从会话/Anchor/scope 确定性派生。
    hint_level: int | None = None
    socratic_exited: bool = False
    continuation_requested: bool = False
    next_passage_available: bool = True
    requested_authors: list[str] = Field(default_factory=list)
    # M15（v1.14）：召回上下文（只含 active 记忆的最小字段）；不替代证据门禁。
    learner_memory: list[dict[str, Any]] = Field(default_factory=list)
    # M15：本 Run EvidencePacket 白名单（提案工具校验用）；None 表示不限制（直接 Loop 无图）。
    evidence_whitelist: list[str] | None = None


class AgentLoopResult(BaseModel):
    """M10 结果（spec 9.8）：只表达执行结果，终态与消息由 M11 负责。"""

    status: Literal["draft", "needs_user_input", "failed", "cancelled"]
    message: dict[str, Any] | None = None  # 仅 draft：最终 assistant 消息
    error_code: str | None = None  # 仅 failed
    error_details: dict[str, Any] = Field(default_factory=dict)
    evidence_span_ids: list[str] = Field(default_factory=list)
    steps: int = Field(default=0, ge=0)
    usage: dict[str, int | float] = Field(default_factory=dict)
    validated: Literal[False] = False
    # M12：本次 Loop 已试尽的检索策略（exact/semantic），refine_retrieval 不得绕过。
    exhausted_strategies: list[str] = Field(default_factory=list)
    # M15：`propose_memory_write` 产生的提案 ID（pending；由执行器进入 awaiting_confirmation）。
    memory_proposal_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_status(self) -> AgentLoopResult:
        if self.status == "failed" and self.error_code is None:
            raise ValueError("failed requires error_code")
        if self.error_code is not None and self.error_code not in RUN_ERROR_CODES:
            raise ValueError(f"error_code 必须来自 spec 9.4：{self.error_code}")
        if self.status == "draft" and self.message is None:
            raise ValueError("draft requires message")
        if self.status != "draft" and self.message is not None:
            raise ValueError("only draft carries message")
        return self
