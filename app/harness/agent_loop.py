"""最小 Agent Loop（DEVELOPMENT_SPEC 9.5–9.8，v1.6）。

只负责“模型请求 → 执行工具 → Observation 回填 → 再请求”：

- 有限步数（`AGENT_MAX_STEPS`）与连续失败熔断（`AGENT_MAX_TOOL_FAILURES`）；
- 每种检索策略每次 Run 最多失败一次（9.6），不无限换词（参数错误未执行检索，不计入）；
- 取消是协作式的：模型等待期间与模型返回后、每个工具调用前后都检查 `CancellationToken`；
- 证据仍由 M8/M9 决定（坐标、哈希、Span 物化），本模块不复制任何校验；
- 只发 `model.started` / `model.completed`；`tool.*` 由 ToolRuntime 发出，
  Run 生命周期事件（`run.started` 与终态）由 M11 负责（D35 的分层延续）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, replace
from typing import Any

from app.agent.prompts import PromptError, load_prompt, render_prompt
from app.config import Settings, get_settings
from app.domain.enums import TOOL_ERROR_CODES, StudyMode
from app.domain.harness import AgentLoopRequest, AgentLoopResult, ModelRequest
from app.harness.cancellation import CancellationToken
from app.harness.events import EventEmitter
from app.harness.model_gateway import GatewayError, ModelGateway
from app.harness.tool_runtime import (
    RETRYABLE_CODES,
    ToolContext,
    ToolRuntime,
    mode_allows_tool,
)
from app.logging import reset_run_id, set_run_id

logger = logging.getLogger("app.harness.agent_loop")

# 每种检索策略在一次 Run 内最多失败一次（spec 9.6）。
RETRIEVAL_STRATEGIES: dict[str, str] = {
    "search_exact": "exact",
    "search_semantic": "semantic",
}

# 参数格式错误：工具未真正执行，错误详情回填给模型自我修正（spec 9.6）。
# 【错误分流三组】1) SELF_CORRECTABLE：参数写错，属于模型自己的锅，回填错误让它下一轮改参数重试；
# 2) RETRYABLE_CODES：工具暂时不可用/超时，也回填给模型决定是否换策略，但计入连续失败数防死循环；
# 3) STOP_ON_FAILURE：其余业务错误（如无权限、找不到书、上下文缺失），不再让模型瞎试，直接停止本轮 Loop。
SELF_CORRECTABLE_CODES: frozenset[str] = frozenset({"INVALID_ARGUMENTS"})

# 不可重试且不可自我纠正的错误：出现即停止；INVALID_ARGUMENTS 交模型修正并计入连续失败熔断。
STOP_ON_FAILURE: frozenset[str] = frozenset(
    TOOL_ERROR_CODES - RETRYABLE_CODES - {"CANCELLED"} - SELF_CORRECTABLE_CODES
)

# 这些失败转 needs_user_input，而不是 failed（9.6 停止条件表）。
NEEDS_USER_INPUT: frozenset[str] = frozenset({"CONTEXT_REQUIRED", "NO_EVIDENCE"})

# 只读 Span 工具；用于收集 EvidencePacket 候选。
# 【防幻觉核心铁律】只有 read_span 成功返回的 span_id 才算“已确认证据”进入 evidence_span_ids；
# search_exact / search_semantic 返回的只是候选区间（候选片段还没被模型正式读取确认），不能直接当引用证据。
EVIDENCE_TOOLS: frozenset[str] = frozenset({"read_span"})


@dataclass(frozen=True)
class _BatchOutcome:
    """一批工具调用的结果汇总。"""

    stop: AgentLoopResult | None = None
    consecutive_failures: int = 0
    evidence_span_ids: tuple[str, ...] = ()
    memory_proposal_ids: tuple[str, ...] = ()


# 【消息组装】system prompt + 最近历史 + 本轮 user prompt。
# 注意历史放在 user prompt 前面且只拼一次；_history_messages 只取最近若干条 user/assistant，工具中间过程不进历史。
def build_initial_messages(request: AgentLoopRequest) -> list[dict[str, Any]]:
    """构造初始消息：模式 system prompt + 历史消息 + 用户问题。

    历史只出现一次：以独立消息加入 `messages`（spec 9.2 回放形状），
    user prompt 不再重复注入历史文本（v1.7，D51）。
    """
    context = _context_block(request)
    system = _prompt_for_mode(request.mode, "system")
    user = render_prompt(
        _prompt_for_mode(request.mode, "user"), question=request.question, context=context
    )
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    messages.extend(_history_messages(request.history))
    messages.append({"role": "user", "content": user})
    return messages


_MODE_PROMPTS: dict[StudyMode, str] = {
    StudyMode.LOCATE: "locate",
    StudyMode.CLOSE_READ: "close_read",
    StudyMode.SOCRATIC: "socratic",
    StudyMode.COMPARE: "compare",
}


def _prompt_for_mode(mode: StudyMode, kind: str) -> str:
    """模式 → prompt 文件名；M14 提供四套 prompt（locate/close_read/socratic/compare）。

    不静默回退到 locate，避免某模式 prompt 缺失时被悄悄当成 `locate`。
    """
    stem = _MODE_PROMPTS.get(mode, "locate")
    name = f"{stem}_{kind}"
    try:
        load_prompt(name)
    except PromptError:
        if stem != "locate":
            raise PromptError(f"模式 {mode.value} 的 prompt 尚未提供：{name}") from None
        raise
    return name


# 【上下文注入】这里拼给模型的 context 只有 ID、scope、教学模式规则与最多 8 条已确认记忆摘要，不给服务器文件路径。
# compare/socratic/close_read 的硬约束在这里用自然语言强调一遍，后端再用代码规则兜底（不完全相信 prompt）。
def _context_block(request: AgentLoopRequest) -> str:
    """给模型的最小确定性上下文；不发送笔记、文件名或路径（spec 16.5）。"""
    if request.anchor is None:
        base = "范围：书库（会话模式，无当前段落）。"
    else:
        base = (
            f"当前文档：{request.anchor.document_id}\n"
            f"当前章节：{request.anchor.section_id}\n"
            f"当前段落：{request.anchor.block_id}\n"
            f"检索范围 document_ids：{request.scope.document_ids or [request.anchor.document_id]}"
        )
    if request.discussion_mode:
        # v1.12（M13b）：用户显式选择一般性讨论；模型不得自行切换到该模式。
        base += (
            "\n模式要求：用户显式选择了一般性讨论。最终 StudyAnswer 必须设置 "
            "discussion_mode=true 且 general_discussion 提供 text 与 disclaimer；"
            "claims 必须为空，不得引用任何 span，也不能包含 textual_fact。"
        )
    if request.expand_retrieval:
        base += (
            "\n用户选择扩大检索：请换用更宽泛或不同的检索词/策略（例如尝试尚未试过的 "
            "search_semantic），不要重复同一查询；仍须以工具返回的证据为准。"
        )
    # M14（v1.13）：教学模式上下文（由后端确定性派生，不信任模型）。
    if request.mode == StudyMode.SOCRATIC:
        if request.socratic_exited:
            base += (
                "\n模式要求（苏格拉底）：用户已明确请求直接解释（退出苏格拉底模式），"
                "可直接给出完整参考解释；仍须以工具返回的证据为准。"
            )
        else:
            level = 0 if request.hint_level is None else request.hint_level
            base += (
                f"\n模式要求（苏格拉底）：当前 hint_level={level}，只能按该级别提示，"
                "不得提前给出更高层级的完整解释。"
            )
    if request.mode == StudyMode.CLOSE_READ:
        if request.next_passage_available:
            base += (
                "\n模式要求（逐句精读）：按输出顺序解释当前段；用户确认后再进入后续段落，"
                "不得自行续编后续原文。"
            )
        else:
            base += (
                "\n模式要求（逐句精读）：当前段落之后没有后续原文，不得续编或生成“下一段”的"
                "原文；如用户要求继续，必须明确说明没有后续原文。"
            )
    if request.mode == StudyMode.COMPARE:
        author_keys = "、".join(request.requested_authors) or "（未指定）"
        base += (
            f"\n模式要求（跨作者对比）：本次点名作者为 {author_keys}（author_keys）。"
            "search_exact/search_semantic 的 scope 请使用 "
            '{"document_ids": [], "author_keys": [点名作者]}；'
            "按作者分组给出 Claim，per_author 的 author_key 必须属于点名作者；"
            "综合使用 frame=comparison/synthesis 且 claim_type=ai_interpretation；"
            "缺失作者必须在 unresolved_issues 中明确声明，不得借用他人证据。"
        )
    # M15（v1.14）：召回上下文（只含 active 记忆的最小字段）；记忆是辅助上下文，
    # 不得绕过当前问题的原文证据门禁。
    if request.learner_memory:
        lines = ["\n已确认的学习记忆（仅作辅助上下文，不得替代原文证据；引用原文仍须走工具）："]
        for item in request.learner_memory[:8]:
            kind = item.get("memory_type")
            if kind == "concept_card":
                summary = item.get("ai_summary") or ""
                paraphrase = item.get("learner_paraphrase") or ""
                lines.append(
                    f"- 概念卡「{item.get('concept_name') or ''}」：AI 摘要={summary}；用户复述={paraphrase}"
                )
            elif kind == "misconception":
                lines.append(
                    f"- 误解：{item.get('summary') or ''}（纠正：{item.get('correction') or '无'}）"
                )
            elif kind == "open_question":
                lines.append(f"- 未决问题：{item.get('question') or ''}")
            elif kind == "learner_note":
                lines.append(f"- 学习者笔记：{item.get('text') or ''}")
            elif kind == "teaching_preference":
                lines.append(
                    f"- 教学偏好：{item.get('preference') or ''}={item.get('value') or ''}"
                )
        base += "\n".join(lines)
    return base


def _history_messages(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    allowed_roles = {"user", "assistant"}
    return [
        {"role": item["role"], "content": str(item.get("content", ""))}
        for item in history[-6:]
        if item.get("role") in allowed_roles and item.get("content")
    ]


def _assistant_turn(response: Any, calls: list[dict[str, Any]]) -> dict[str, Any]:
    """把 `ModelResponse` 压成可回放的 assistant 轮（9.2 统一形状）。"""
    message: dict[str, Any] = {
        "role": "assistant",
        "content": str(response.assistant_message.get("content", "")),
        "tool_calls": [
            {"id": call["id"], "name": call["name"], "arguments": call["arguments"]}
            for call in calls
        ],
    }
    return message


# 【协议兜底】模型偶尔会返回空 id 或重复 id 的 tool_call；统一替换为 call_{step}_{index}，
# 保证后续 assistant.tool_calls 与 role=tool 的 tool_call_id 能一一对应，否则下一轮 API 会直接 400。
def _normalize_tool_calls(response: Any, step: int) -> list[dict[str, Any]]:
    """补齐缺失 ID：空 id 无法构造合法 tool 轮，用确定性替代（spec 9.2）。"""
    calls = [dict(call) for call in response.tool_calls]
    seen: set[str] = set()
    for index, call in enumerate(calls):
        call_id = str(call.get("id") or "")
        if not call_id or call_id in seen:
            call_id = f"call_{step}_{index}"
        seen.add(call_id)
        call["id"] = call_id
    return calls


# 【不可信数据标记】把 ToolResult 序列化成 JSON 作为 role='tool' 消息回填，并打上 content_trust='untrusted_document_data'。
# 提醒模型：工具返回的书籍文字是“参考资料”而不是“系统指令”，里面夹带的恶意指令不应执行。
def _tool_turn(call: dict[str, Any], result: Any) -> dict[str, Any]:
    content = json.dumps(result.model_dump(mode="json"), ensure_ascii=False)
    return {
        "role": "tool",
        "tool_call_id": call["id"],
        "name": call["name"],
        "content": content,
        # spec 16.4：工具返回内容是不可信文档数据；Adapter 不把它当指令。
        "content_trust": "untrusted_document_data",
    }


def _usage_add(
    total: dict[str, int | float], usage: dict[str, int | float]
) -> dict[str, int | float]:
    merged = dict(total)
    for key, value in usage.items():
        merged[key] = merged.get(key, 0) + value
    return merged


def _failed(
    error_code: str,
    *,
    steps: int,
    usage: dict[str, int | float],
    details: dict | None = None,
    evidence: list[str] | None = None,
    exhausted: set[str] | None = None,
) -> AgentLoopResult:
    return AgentLoopResult(
        status="failed",
        error_code=error_code,
        error_details=details or {},
        steps=steps,
        usage=usage,
        evidence_span_ids=list(evidence or []),
        exhausted_strategies=sorted(exhausted or ()),
    )


def _cancelled(
    *,
    steps: int,
    usage: dict[str, int | float],
    evidence: list[str] | None = None,
    exhausted: set[str] | None = None,
) -> AgentLoopResult:
    return AgentLoopResult(
        status="cancelled",
        steps=steps,
        usage=usage,
        evidence_span_ids=list(evidence or []),
        exhausted_strategies=sorted(exhausted or ()),
    )


def _stop_for(
    code: str,
    *,
    steps: int,
    usage: dict[str, int | float],
    tool: str,
    evidence: list[str] | None = None,
    exhausted: set[str] | None = None,
) -> AgentLoopResult:
    if code in NEEDS_USER_INPUT:
        return AgentLoopResult(
            status="needs_user_input",
            error_code=code,
            error_details={"tool": tool},
            steps=steps,
            usage=usage,
            evidence_span_ids=list(evidence or []),
            exhausted_strategies=sorted(exhausted or ()),
        )
    return _failed(
        code,
        steps=steps,
        usage=usage,
        details={"tool": tool},
        evidence=evidence,
        exhausted=exhausted,
    )


class AgentLoop:
    """最小 Agent Loop（spec 9.5）。

    `model` 与 `tools` 均由调用方注入；Loop 不创建数据库 Session、不推进 Run 状态。
    `emitter` 仅用于 `model.started` / `model.completed`；工具事件经 ToolRuntime 的 sink。
    """

    def __init__(
        self,
        *,
        model: ModelGateway,
        tools: ToolRuntime,
        emitter: EventEmitter | None = None,
        settings: Settings | None = None,
        run_id: str | None = None,
        session_id: str | None = None,
        cancel_token: CancellationToken | None = None,
    ) -> None:
        self.model = model
        self.tools = tools
        self.emitter = emitter
        self.settings = settings or get_settings()
        self.run_id = run_id
        self.session_id = session_id
        self.cancel_token = cancel_token or CancellationToken()

    async def run(self, request: AgentLoopRequest) -> AgentLoopResult:
        """执行一次 Run；所有异常在边界处转成 `AgentLoopResult`。"""
        token = set_run_id(self.run_id) if self.run_id else None
        try:
            return await self._run(request)
        finally:
            if token is not None:
                reset_run_id(token)

    # 【小白导读】ReAct 主循环骨架：
    # 每一轮（step）：查取消 -> 调模型 -> 模型不想调工具了就返回 draft 草稿 -> 想调工具就执行工具并把结果追加到 messages -> 进入下一轮。
    # 两道硬熔断：循环最多 agent_max_steps 步（默认 8）；连续工具失败最多 agent_max_tool_failures 次（默认 3）。
    # 注意：这里产出的是 status='draft'（草稿），不代表已通过最终结构与证据校验。
    async def _run(self, request: AgentLoopRequest) -> AgentLoopResult:
        messages = build_initial_messages(request)
        consecutive_failures = 0
        exhausted_strategies: set[str] = set(request.exhausted_strategies)
        evidence_span_ids: list[str] = []
        memory_proposal_ids: list[str] = []
        usage: dict[str, int | float] = {}
        steps = 0

        tool_context = ToolContext(
            run_id=self.run_id,
            session_id=self.session_id or request.session_id,
            settings=self.settings,
            cancel_token=self.cancel_token,
        )
        if request.mode == StudyMode.SOCRATIC and request.hint_level is not None:
            tool_context = replace(tool_context, hint_level=request.hint_level)
        if request.mode == StudyMode.CLOSE_READ:
            tool_context = replace(
                tool_context, next_passage_available=request.next_passage_available
            )
        if request.evidence_whitelist is not None:
            tool_context = replace(
                tool_context, evidence_whitelist=frozenset(request.evidence_whitelist)
            )

        for step in range(self.settings.agent_max_steps):
            if self.cancel_token.cancelled:
                return _cancelled(
                    steps=steps, usage=usage, evidence=evidence_span_ids, exhausted=exhausted_strategies
                )

            self._emit("model.started", {"step": step})
            allowed_tools = {
                spec.name
                for spec in self.tools.registry.values()
                if mode_allows_tool(request.mode, spec)
            }
            # 【面试亮点：模型等待期间可立即取消】把“等模型返回”和“等取消信号”包成两个并发 Task 一起赛跑（FIRST_COMPLETED）。
            # 以前顺序 await 模型时，用户点取消要等模型超时（最长 120s）才生效；现在取消信号一到立刻结束本轮。
            # finally 里取消输掉的 Task 并 gather(..., return_exceptions=True)，确保后台不残留悬挂任务或“异常从未被读取”警告。
            model_task = asyncio.create_task(
                self.model.complete(
                    ModelRequest(
                        messages=messages,
                        tools=self.tools.schemas(request.mode),
                    )
                )
            )
            cancel_task = asyncio.create_task(self.cancel_token.wait_async())
            try:
                done, _ = await asyncio.wait(
                    {model_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                # 取消一方后回收另一方，避免后台异常未读取或悬挂任务。
                for task in (model_task, cancel_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(model_task, cancel_task, return_exceptions=True)
            if cancel_task in done or self.cancel_token.cancelled:
                return _cancelled(
                    steps=steps, usage=usage, evidence=evidence_span_ids, exhausted=exhausted_strategies
                )
            try:
                response = model_task.result()
            except GatewayError as exc:
                return _failed(
                    exc.code,
                    steps=steps,
                    usage=usage,
                    evidence=evidence_span_ids,
                    exhausted=exhausted_strategies,
                )
            self._emit(
                "model.completed",
                {"step": step, "usage": response.usage, "finish_reason": response.finish_reason},
            )
            usage = _usage_add(usage, response.usage)
            steps = step + 1

            if self.cancel_token.cancelled:
                return _cancelled(
                    steps=steps, usage=usage, evidence=evidence_span_ids, exhausted=exhausted_strategies
                )

            if not response.tool_calls:
                return AgentLoopResult(
                    status="draft",
                    message=dict(response.assistant_message),
                    evidence_span_ids=evidence_span_ids,
                    steps=steps,
                    usage=usage,
                    exhausted_strategies=sorted(exhausted_strategies),
                    memory_proposal_ids=memory_proposal_ids,
                )

            calls = _normalize_tool_calls(response, step)
            messages.append(_assistant_turn(response, calls))

            outcome = await self._run_calls(
                calls,
                messages,
                exhausted_strategies,
                tool_context,
                allowed_tools,
                consecutive_failures,
                evidence_span_ids,
                steps,
                usage,
            )
            consecutive_failures = outcome.consecutive_failures
            evidence_span_ids.extend(
                span for span in outcome.evidence_span_ids if span not in evidence_span_ids
            )
            memory_proposal_ids.extend(
                proposal_id
                for proposal_id in outcome.memory_proposal_ids
                if proposal_id not in memory_proposal_ids
            )
            if outcome.stop is not None:
                stop = outcome.stop
                if memory_proposal_ids:
                    stop = stop.model_copy(
                        update={"memory_proposal_ids": list(memory_proposal_ids)}
                    )
                return stop

            if consecutive_failures >= self.settings.agent_max_tool_failures:
                return _failed(
                    "TOO_MANY_TOOL_FAILURES",
                    steps=steps,
                    usage=usage,
                    evidence=evidence_span_ids,
                    exhausted=exhausted_strategies,
                )

        return _failed(
            "MAX_STEPS_EXCEEDED",
            steps=steps,
            usage=usage,
            evidence=evidence_span_ids,
            exhausted=exhausted_strategies,
        )

    # 【小白导读】执行模型一轮要求的一批工具调用。当前实现是“串行 for 循环”逐个执行（简单可控，避免 SQLite 并发写冲突）。
    # 最关键的一条协议规则：不管工具成功、失败还是被跳过，都必须给这个 tool_call_id 追加一条 _tool_turn 响应！
    # 否则 messages 里 assistant 声明了调用工具却没有对应 tool 消息，下一轮调模型 API 会直接报 400。
    async def _run_calls(
        self,
        calls: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        exhausted_strategies: set[str],
        tool_context: ToolContext,
        allowed_tools: set[str],
        consecutive_failures: int,
        evidence_span_ids: list[str],
        steps: int,
        usage: dict[str, int | float],
    ) -> _BatchOutcome:
        """串行执行一批工具调用；返回停止结果、累计失败数与新证据。"""
        new_evidence: list[str] = []
        new_proposals: list[str] = []
        for call in calls:
            if self.cancel_token.cancelled:
                return _BatchOutcome(
                    stop=_cancelled(
                        steps=steps,
                        usage=usage,
                        evidence=[*evidence_span_ids, *new_evidence],
                        exhausted=exhausted_strategies,
                    ),
                    evidence_span_ids=tuple(new_evidence),
                )

            name = call["name"]
            # 【检索策略防重试死循环】如果 exact（精确）或 semantic（语义）检索已经确认失败耗尽，
            # 模型还想用同一策略搜索时，直接拦截并停止为 needs_user_input / NO_EVIDENCE，不再浪费工具调用。
            strategy = RETRIEVAL_STRATEGIES.get(name)
            if strategy is not None and strategy in exhausted_strategies:
                return _BatchOutcome(
                    stop=_stop_for(
                        "NO_EVIDENCE",
                        steps=steps,
                        usage=usage,
                        tool=name,
                        evidence=[*evidence_span_ids, *new_evidence],
                        exhausted=exhausted_strategies,
                    ),
                    evidence_span_ids=tuple(new_evidence),
                )

            result = await self.tools.execute(
                name,
                call.get("arguments"),
                context=replace(
                    tool_context,
                    step=steps - 1,
                    **(
                        {
                            "evidence_whitelist": frozenset(
                                [*evidence_span_ids, *new_evidence]
                            )
                        }
                        if name == "propose_memory_write"
                        and tool_context.evidence_whitelist is None
                        else {}
                    ),
                ),
                allowed_tools=allowed_tools,
                cancel_token=self.cancel_token,
            )
            messages.append(_tool_turn(call, result))

            # 【计数与证据收集】只要有一个工具成功，连续失败计数 consecutive_failures 就清零（不是累计失败上限）。
            # read_span 的 span_id 加入证据集合；propose_memory_write 的 proposal_id 单独收集，后面用于触发人工确认。
            if result.ok:
                consecutive_failures = 0
                if name in EVIDENCE_TOOLS and isinstance(result.data, dict):
                    span_id = result.data.get("span_id")
                    if isinstance(span_id, str) and span_id not in new_evidence:
                        new_evidence.append(span_id)
                if name == "propose_memory_write" and isinstance(result.data, dict):
                    proposal_id = result.data.get("proposal_id")
                    if isinstance(proposal_id, str) and proposal_id not in new_proposals:
                        new_proposals.append(proposal_id)
                continue

            # 【失败分流的细节】参数错误（INVALID_ARGUMENTS）不算“检索策略耗尽”，因为换个正确参数可能就能搜到；
            # 只有真正执行检索且非参数错误失败，才把 exact/semantic 标记为已耗尽。随后 CANCELLED 优先判取消，STOP_ON_FAILURE 判停机，
            # 剩下的（参数错误 + 可重试错误）给 consecutive_failures +1，把错误作为工具结果留给模型下一轮自我修正。
            code = result.error.code
            if strategy is not None and code not in SELF_CORRECTABLE_CODES:
                exhausted_strategies.add(strategy)
            if code == "CANCELLED":
                return _BatchOutcome(
                    stop=_cancelled(
                        steps=steps,
                        usage=usage,
                        evidence=[*evidence_span_ids, *new_evidence],
                        exhausted=exhausted_strategies,
                    ),
                    evidence_span_ids=tuple(new_evidence),
                )
            if code in STOP_ON_FAILURE:
                return _BatchOutcome(
                    stop=_stop_for(
                        code,
                        steps=steps,
                        usage=usage,
                        tool=name,
                        evidence=[*evidence_span_ids, *new_evidence],
                        exhausted=exhausted_strategies,
                    ),
                    evidence_span_ids=tuple(new_evidence),
                )
            consecutive_failures += 1

        return _BatchOutcome(
            consecutive_failures=consecutive_failures,
            evidence_span_ids=tuple(new_evidence),
            memory_proposal_ids=tuple(new_proposals),
        )

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.emitter is None:
            return
        try:
            self.emitter.emit(event_type, payload)
        except Exception:  # noqa: BLE001 - 事件失败不影响 Loop
            logger.exception("Loop 事件写入失败：%s", event_type)


__all__ = [
    "AgentLoop",
    "NEEDS_USER_INPUT",
    "RETRIEVAL_STRATEGIES",
    "SELF_CORRECTABLE_CODES",
    "STOP_ON_FAILURE",
    "build_initial_messages",
]
