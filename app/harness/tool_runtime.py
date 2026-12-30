"""工具运行时（DEVELOPMENT_SPEC 9.3–9.4、10.1，v1.5）。

职责边界：
- 参数形状校验（Pydantic）→ 调用 M8 确定性服务 → 包装 `ToolResult`；
- **不复制** M8 的坐标、哈希、证据校验；工具层只负责调度与错误映射；
- 每次调用独立线程、独立数据库 Session，异步入口不在事件循环里跑阻塞 SQL；
- 两阶段计时（`started → executed → finished`），每段独立超时（A.9 D30）；
- 超时/取消后不把迟到结果回填模型，但已发生的幂等写库（Span）保留。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.domain.enums import TOOL_ERROR_CODES, StudyMode
from app.domain.harness import (
    FindConceptMentionsArgs,
    GetLearnerMemoryArgs,
    ProposeMemoryWriteArgs,
    ReadNeighborsArgs,
    ReadSpanArgs,
    ResolveContextArgs,
    SearchArgs,
)
from app.domain.models import (
    ConceptMentionsResult,
    ContextResolution,
    NeighborResult,
    SpanView,
    ToolError,
    ToolResult,
)
from app.harness.cancellation import CancellationToken, CancelledError
from app.logging import reset_run_id, set_run_id
from app.repository import books as books_repo
from app.repository.db import get_session_factory
from app.retrieval import context as context_service
from app.services import evidence as evidence_service
from app.services import memory as memory_service
from app.services import search as search_service
from app.services.errors import ServiceError

logger = logging.getLogger("app.harness.tool")

Permission = Literal["read_only", "proposal"]

# spec 9.4 的 retryable 判定表（A.9 D31）。
# 【安全与口径】哪些错误码算“暂时性、可重试”，由服务端这张表硬编码决定，绝不采信模型自己声称“可以再试”。
# 注意：这里的 retryable 是告诉模型/上层“换条件再试可能成功”，框架不会傻乎乎地原地自动重跑业务工具。
RETRYABLE_CODES: frozenset[str] = frozenset(
    {
        "DOCUMENT_NOT_READY",
        "DOCUMENT_DELETING",
        "INDEX_NOT_READY",
        "PROVIDER_UNAVAILABLE",
        "TIMEOUT",
    }
)
KNOWN_ERROR_CODES: frozenset[str] = TOOL_ERROR_CODES

EventSink = Callable[[str, dict[str, Any]], Any]


def is_retryable(code: str) -> bool:
    return code in RETRYABLE_CODES


@dataclass(frozen=True)
class ToolContext:
    """一次工具调用的 Run 上下文；`run_id` 仅在 Run 内物化 Span 时使用。"""

    run_id: str | None = None
    session_id: str | None = None
    settings: Settings | None = None
    cancel_token: CancellationToken | None = None
    step: int | None = None  # M10 Loop 的当前轮次，仅供事件与日志定位
    # M14（v1.13）：教学模式上下文（Socratic 提示级别 / Close Read 是否有后续原文）。
    hint_level: int | None = None
    next_passage_available: bool | None = None
    # M15（v1.14）：本 Run 的 EvidencePacket 白名单（`propose_memory_write` 校验用）；
    # None 表示不限制（测试/无图直接 Loop 兼容）。
    evidence_whitelist: frozenset[str] | None = None

    @property
    def effective_settings(self) -> Settings:
        return self.settings or get_settings()


Handler = Callable[[Session, BaseModel, ToolContext], Any]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    permission: Permission
    handler: Handler

    # 【小白导读】把工具的 Pydantic 参数模型转成 OpenAI function calling 需要的 JSON Schema（name/description/parameters）。
    # 工具的 args_model 普遍设置 extra='forbid'，模型多编一个字段都会被拒绝。
    def json_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_model.model_json_schema(),
            },
        }


@dataclass
class _LateCompletion:
    name: str
    stage: str


def _validation_details(exc: ValidationError) -> dict[str, Any]:
    """只暴露 loc/msg/type，不回显参数值，避免把用户正文整段塞进事件。"""
    return {
        "errors": [
            {"loc": list(error.get("loc", ())), "msg": error.get("msg"), "type": error.get("type")}
            for error in exc.errors()[:8]
        ]
    }


def _service_error_as_tool_error(exc: ServiceError) -> ToolError:
    code = exc.code if exc.code in KNOWN_ERROR_CODES else "INTERNAL_ERROR"
    details = {k: v for k, v in (exc.details or {}).items() if k not in {"stack", "traceback"}}
    return ToolError(code=code, message=exc.message, retryable=is_retryable(code), details=details)


def _serialize(data: Any) -> dict[str, Any] | list[Any]:
    if isinstance(data, BaseModel):
        return data.model_dump(mode="json")
    if isinstance(data, dict):
        return data
    if isinstance(data, list):
        return data
    raise ServiceError("INTERNAL_ERROR", "工具返回值必须是 Pydantic 模型、dict 或 list。")


def _read_span(session: Session, args: ReadSpanArgs, context: ToolContext) -> SpanView:
    settings = context.effective_settings
    if args.span_id is None and args.start is not None and args.end is not None and (
        args.end - args.start > settings.tool_span_max_chars
    ):
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"单次 read_span 区间不得超过 {settings.tool_span_max_chars} 字符。",
            422,
            {"block_id": args.block_id, "start": args.start, "end": args.end},
        )
    # v1.21（N1.1 真实模型联调）：坐标越界属于模型可自我改参的 INVALID_ARGUMENTS，
    # 不是原文篡改的 SPAN_INTEGRITY_ERROR。这里在调用证据服务前先预检，
    # 并返回 block_length / valid_range 供模型下一轮改参（不物化 Span）。
    if args.span_id is None and args.block_id is not None:
        block = books_repo.get_block(session, args.block_id)
        if block is not None:
            block_length = len(block.text)
            if (
                args.start is None
                or args.end is None
                or args.start < 0
                or args.end < 0
                or args.start >= args.end
                or args.end > block_length
            ):
                raise ServiceError(
                    "INVALID_ARGUMENTS",
                    "read_span 坐标越界：需满足 0 <= start < end <= block_length。",
                    422,
                    {
                        "block_id": args.block_id,
                        "start": args.start,
                        "end": args.end,
                        "block_length": block_length,
                        "valid_range": [0, block_length],
                    },
                )
    view = evidence_service.read_span(
        session,
        span_id=args.span_id,
        block_id=args.block_id,
        start=args.start,
        end=args.end,
        source_role=args.source_role,
        created_by_run_id=context.run_id,
    )
    if len(view.exact_text) > settings.tool_span_max_chars:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"单条证据超过 {settings.tool_span_max_chars} 字符，请缩小选区。",
            422,
            {"span_id": view.span_id},
        )
    return view


def _search_limit(args: SearchArgs, settings: Settings) -> int:
    return args.limit if args.limit is not None else settings.retrieval_limit


# 【小白导读】全项目 8 个工具的注册表：7 个 read_only 只读工具 + 1 个 proposal 权限的记忆提案工具。
# 模型永远看不到“直接写正式记忆”的工具；写记忆只能先生成 pending 提案等人批准。
def build_default_registry(settings: Settings | None = None) -> dict[str, ToolSpec]:
    """M9 工具注册表：只包装 M8 已完成的六个确定性服务（A.9 D35）。"""
    settings = settings or get_settings()

    def resolve(session: Session, args: ResolveContextArgs, context: ToolContext) -> ContextResolution:
        return context_service.resolve_reading_context(session, anchor=args.anchor)

    def search_exact(session: Session, args: SearchArgs, context: ToolContext) -> Any:
        return search_service.search_exact(
            session,
            scope=args.scope,
            query=args.query,
            limit=_search_limit(args, settings),
            exclude_block_ids=args.exclude_block_ids,
        )

    def search_semantic(session: Session, args: SearchArgs, context: ToolContext) -> Any:
        return search_service.search_semantic(
            session,
            scope=args.scope,
            query=args.query,
            limit=_search_limit(args, settings),
            exclude_block_ids=args.exclude_block_ids,
        )

    def neighbors(session: Session, args: ReadNeighborsArgs, context: ToolContext) -> NeighborResult:
        result = context_service.read_neighbors(
            session,
            document_id=args.document_id,
            block_id=args.block_id,
            before=args.before,
            after=args.after,
            include_notes=args.include_notes,
            max_chars=args.max_chars,
        )
        # M14：close_read 不续编 —— 相邻查询已覆盖到文末时显式告知模型没有后续原文。
        if context.next_passage_available is False and not result.has_more_after:
            anchor_pos = next(
                (
                    index
                    for index, block in enumerate(result.blocks)
                    if block.is_anchor
                ),
                None,
            )
            has_after = anchor_pos is not None and anchor_pos < len(result.blocks) - 1
            if not has_after:
                note = "当前段落之后没有后续原文，不得续编或生成“下一段”的原文。"
                if note not in result.messages:
                    result.messages.append(note)
        return result

    def mentions(
        session: Session, args: FindConceptMentionsArgs, context: ToolContext
    ) -> ConceptMentionsResult:
        return context_service.find_concept_mentions(
            session,
            scope=args.scope,
            concept=args.concept,
            aliases=args.aliases or None,
            mention_kind=args.mention_kind,
            limit=args.limit,
        )

    def get_learner_memory(
        session: Session, args: GetLearnerMemoryArgs, context: ToolContext  # noqa: ARG001
    ) -> dict[str, Any]:
        rows = memory_service.recall_memories(
            session,
            work_id=args.work_id,
            concept_id=args.concept_id,
            include_unresolved=args.include_unresolved,
            limit=args.limit,
        )
        return {
            "items": [memory_service.serialize_memory(session, row) for row in rows],
            "limit": args.limit,
        }

    def propose_memory_write(
        session: Session, args: ProposeMemoryWriteArgs, context: ToolContext
    ) -> dict[str, Any]:
        if not args.evidence_span_ids:
            raise ServiceError(
                "INVALID_ARGUMENTS", "记忆提案必须给出 evidence_span_ids。", 422
            )
        if context.evidence_whitelist is not None:
            unknown = [
                span_id
                for span_id in args.evidence_span_ids
                if span_id not in context.evidence_whitelist
            ]
            if unknown:
                raise ServiceError(
                    "INVALID_ARGUMENTS",
                    "记忆提案的证据必须来自本次 Run 的 EvidencePacket。",
                    422,
                    {"unknown_span_ids": unknown},
                )
        else:
            from app.repository.models import Span

            unknown = [
                span_id
                for span_id in args.evidence_span_ids
                if session.get(Span, span_id) is None
            ]
            if unknown:
                raise ServiceError(
                    "INVALID_ARGUMENTS",
                    "记忆提案引用了不存在的 Span。",
                    422,
                    {"unknown_span_ids": unknown},
                )
        row = memory_service.create_proposal(
            session,
            run_id=context.run_id,
            memory_type=args.memory_type,
            payload=args.payload,
            evidence=list(args.evidence_span_ids),
            scope_work_id=args.scope_work_id,
            scope_document_id=args.scope_document_id,
        )
        return {
            "proposal_id": row.id,
            "memory_type": row.memory_type,
            "status": row.status,
        }

    return {
        "resolve_reading_context": ToolSpec(
            name="resolve_reading_context",
            description="确认当前作品、版本、文档和阅读锚点，消除“这段文字在哪里”的歧义。",
            args_model=ResolveContextArgs,
            permission="read_only",
            handler=resolve,
        ),
        "search_exact": ToolSpec(
            name="search_exact",
            description="按关键词精确检索原文，返回候选区间与后端切片的 exact_text。",
            args_model=SearchArgs,
            permission="read_only",
            handler=search_exact,
        ),
        "search_semantic": ToolSpec(
            name="search_semantic",
            description="按语义相似度检索原文；索引未就绪时返回 INDEX_NOT_READY，可降级为精确检索。",
            args_model=SearchArgs,
            permission="read_only",
            handler=search_semantic,
        ),
        "read_span": ToolSpec(
            name="read_span",
            description=(
                "读取既有证据，或用坐标物化并读取证据；exact_text 由后端现切。"
                "坐标必须满足 0 <= start < end <= 块长度（可先 read_neighbors 读取 blocks[].text，"
                "或 read_span(span_id=...) 取整段）；越界会返回 INVALID_ARGUMENTS 并附 block_length。"
            ),
            args_model=ReadSpanArgs,
            permission="read_only",
            handler=_read_span,
        ),
        "read_neighbors": ToolSpec(
            name="read_neighbors",
            description="按阅读顺序读取当前段落的前后文，逐 Block 返回并保留当前段。",
            args_model=ReadNeighborsArgs,
            permission="read_only",
            handler=neighbors,
        ),
        "find_concept_mentions": ToolSpec(
            name="find_concept_mentions",
            description="按阅读顺序返回概念出现候选；定义与限定只是候选，不视为事实。",
            args_model=FindConceptMentionsArgs,
            permission="read_only",
            handler=mentions,
        ),
        "get_learner_memory": ToolSpec(
            name="get_learner_memory",
            description="读取已确认（active）的概念卡、用户复述、未决问题与误解；不返回其他作品的记忆。",
            args_model=GetLearnerMemoryArgs,
            permission="read_only",
            handler=get_learner_memory,
        ),
        "propose_memory_write": ToolSpec(
            name="propose_memory_write",
            description="提出一条记忆写入提案（pending）；不直接写正式记忆，等待用户确认。",
            args_model=ProposeMemoryWriteArgs,
            permission="proposal",
            handler=propose_memory_write,
        ),
    }


@dataclass
class ToolRuntime:
    """工具注册表与执行器（spec 9.3）。

    `session_factory` 可以是 `sessionmaker`、返回 Session 的工厂、或 `None`（用全局配置）。
    每次调用都新建 Session；不共享请求 Session。
    """

    registry: dict[str, ToolSpec] = field(default_factory=build_default_registry)
    session_factory: Any = None
    settings: Settings | None = None
    event_sink: EventSink | None = None
    timeout_seconds: float | None = None
    max_workers: int = 4
    # 超时检查的轮询粒度；测试可调小以缩短等待（生产下无需关心精度）。
    poll_interval_seconds: float = 0.02
    _executor: ThreadPoolExecutor = field(init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers, thread_name_prefix="tool-runtime"
        )
        if self.session_factory is None:
            self.session_factory = get_session_factory()

    # ------------------------------------------------------------------ API
    @property
    def effective_settings(self) -> Settings:
        return self.settings or get_settings()

    def schemas(self, mode: StudyMode | None = None) -> list[dict[str, Any]]:
        """工具 JSON Schema 列表；传 `mode` 时只暴露该模式允许的工具（16.4 白名单）。"""
        specs = self.registry.values()
        if mode is not None:
            specs = [spec for spec in specs if mode_allows_tool(mode, spec)]
        return [spec.json_schema() for spec in specs]

    def register(self, spec: ToolSpec) -> None:
        self.registry[spec.name] = spec

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=False)

    def __enter__(self) -> ToolRuntime:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -------------------------------------------------------------- execute
    # 【小白导读】工具执行总闸门。模型返回的 tool_call 只是“调用申请”，真正的执行权在这里。
    # 固定安检顺序：工具存在 -> allowed_tools 白名单 -> 取消检查 -> Pydantic 参数校验 -> 发 started 事件 -> 两阶段超时执行。
    async def execute(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        context: ToolContext | None = None,
        allowed_tools: set[str] | None = None,
        cancel_token: CancellationToken | None = None,
    ) -> ToolResult:
        """执行一次工具调用；所有异常都转为 `ToolResult(ok=false)`。"""
        context = context or ToolContext(settings=self.effective_settings)
        token = cancel_token or context.cancel_token
        spec = self.registry.get(name)
        result: ToolResult
        started_at = time.monotonic()
        elapsed_ms = 0

        if spec is None:
            result = self._error(
                ToolError(code="INVALID_ARGUMENTS", message=f"未知工具：{name}", details={"tool": name})
            )
            self._emit_finished(name, result, 0, context)
            return result
        if allowed_tools is not None and name not in allowed_tools:
            result = self._error(
                ToolError(code="PERMISSION_DENIED", message="当前 Run 不允许调用该工具。", details={"tool": name})
            )
            self._emit_finished(name, result, 0, context)
            return result
        if token is not None and token.cancelled:
            result = self._error(ToolError(code="CANCELLED", message="用户已取消。"))
            self._emit_finished(name, result, 0, context)
            return result

        # 【防注入细节】参数校验失败时 _validation_details 只回传字段位置 loc / 错误类型 type，不回显模型传入的参数原文，
        # 既节省 token 又避免脏数据进入日志或后续提示词。
        try:
            args = spec.args_model.model_validate(arguments or {})
        except ValidationError as exc:
            result = self._error(
                ToolError(code="INVALID_ARGUMENTS", message="工具参数不合法。", details=_validation_details(exc))
            )
            self._emit_finished(name, result, 0, context)
            return result

        # 【最小暴露原则】事件里只记录参数名列表 argument_keys，不记录参数值，防止敏感内容随事件落盘。
        self._emit("tool.started", {
            "name": name,
            "argument_keys": sorted(arguments or {}),
            **({"step": context.step} if context.step is not None else {}),
        })
        started_wait = self._submit_start(spec, args, context)
        timeout = self.timeout_seconds or self.effective_settings.tool_timeout_seconds

        # 【两阶段超时 - 第 1 阶段：排队】工具跑在线程池里，池满时会先排队。
        # 这里等 worker 线程把 started 事件置位；排队超过 timeout 或用户取消就立刻返回，并挂 _late_callback 处理迟到结果。
        # 【面试改进点】阶段 1 和阶段 2 各自独立计满一个 timeout，最坏总等待接近 2*timeout（默认约 60s）；
        # 更严谨的做法是用一个统一的绝对 deadline（如 time.monotonic() + timeout）贯穿两阶段。
        # 阶段 1：等待线程真正开始执行；排队过久即 TIMEOUT，等待期间响应取消。
        deadline_started = time.monotonic() + timeout
        while not started_wait.started.is_set():
            if token is not None and token.cancelled:
                started_wait.future.add_done_callback(self._late_callback(name, "started"))
                result = self._error(ToolError(code="CANCELLED", message="用户已取消。"))
                elapsed_ms = int((time.monotonic() - started_at) * 1000)
                self._emit_finished(name, result, elapsed_ms, context)
                return result
            if time.monotonic() >= deadline_started:
                started_wait.future.add_done_callback(self._late_callback(name, "started"))
                result = self._error(ToolError(code="TIMEOUT", message="工具等待执行超时。", retryable=True, details={"stage": "started"}))
                elapsed_ms = int((time.monotonic() - started_at) * 1000)
                self._emit_finished(name, result, elapsed_ms, context)
                return result
            await asyncio.sleep(self.poll_interval_seconds)

        # 【两阶段超时 - 第 2 阶段：执行】asyncio.shield 保护底层 future 不被短周期 wait_for 取消掉；
        # 每次只等 poll_interval_seconds 就醒来检查一次 token.cancelled，实现“执行中也能及时响应取消”。
        # 阶段 2：等待执行完成；超时或取消后不杀线程，只放弃回填。
        try:
            deadline = time.monotonic() + timeout
            while True:
                if token is not None and token.cancelled:
                    started_wait.future.add_done_callback(self._late_callback(name, "executed"))
                    result = self._error(ToolError(code="CANCELLED", message="用户已取消。"))
                    elapsed_ms = int((time.monotonic() - started_at) * 1000)
                    self._emit_finished(name, result, elapsed_ms, context)
                    return result
                try:
                    data = await asyncio.wait_for(
                        asyncio.shield(started_wait.future), self.poll_interval_seconds
                    )
                    break
                except TimeoutError:
                    if time.monotonic() >= deadline:
                        started_wait.future.add_done_callback(self._late_callback(name, "executed"))
                        result = self._error(
                            ToolError(code="TIMEOUT", message="工具执行超时。", retryable=True, details={"stage": "executed"})
                        )
                        elapsed_ms = int((time.monotonic() - started_at) * 1000)
                        self._emit_finished(name, result, elapsed_ms, context)
                        return result
        except _WorkerError as exc:
            result = self._error(self._map_exception(exc))
            elapsed_ms = int((time.monotonic() - started_at) * 1000)
            self._emit_finished(name, result, elapsed_ms, context)
            return result

        elapsed_ms = int((time.monotonic() - started_at) * 1000)
        if token is not None and token.cancelled:
            # 完成但已取消：不回填模型；幂等写库不回滚。
            result = self._error(ToolError(code="CANCELLED", message="用户已取消。"))
            self._emit_finished(name, result, elapsed_ms, context)
            return result

        # 【上下文保护】工具结果超过 tool_result_max_chars（默认 30000 字符）直接判失败回填错误，
        # 绝不把超长原文塞进模型上下文窗口（防止上下文爆炸与成本失控）。
        if data is None:
            data = {}
        try:
            payload = json.dumps(data, ensure_ascii=False)
        except (TypeError, ValueError):
            result = self._error(self._map_exception(ServiceError("INTERNAL_ERROR", "工具结果无法序列化。")))
        else:
            if len(payload) > self.effective_settings.tool_result_max_chars:
                result = self._error(
                    ToolError(
                        code="INTERNAL_ERROR",
                        message="工具返回体超过大小上限，已拒绝回填。",
                        details={"max_chars": self.effective_settings.tool_result_max_chars},
                    )
                )
            else:
                result = ToolResult(ok=True, data=data)
        self._emit_finished(name, result, elapsed_ms, context)
        return result

    # -------------------------------------------------------------- helpers
    def _submit_start(
        self, spec: ToolSpec, args: BaseModel, context: ToolContext
    ) -> _Submitted:
        started = threading.Event()
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(self._executor, self._run_in_thread, spec, args, context, started)
        return _Submitted(started=started, future=future)

    # 【线程与数据库隔离】在独立 worker 线程里执行同步 SQLAlchemy 操作：
    # 1) 每次新建独立 Session，绝不跨线程共享 Session（SQLAlchemy Session 非线程安全）；
    # 2) 成功 commit，异常 rollback 并用 _WorkerError 包裹原异常跨线程带回；
    # 3) finally 关闭 Session 并清理 ContextVar。
    # 【面试考点】Python 无法安全强杀运行中的线程，所以超时只是主协程不等它了，线程仍会跑完；
    # 这正是工具必须设计成只读或幂等写的原因——迟到结果由 _late_callback 吞掉，不写回给模型。
    def _run_in_thread(
        self, spec: ToolSpec, args: BaseModel, context: ToolContext, started: threading.Event
    ) -> Any:
        run_token = set_run_id(context.run_id) if context.run_id else None
        started.set()
        session: Session | None = None
        try:
            session = self._new_session()
            raw = spec.handler(session, args, context)
            session.commit()
            return _serialize(raw)
        except BaseException as exc:  # noqa: BLE001 - 线程边界必须转交
            if session is not None:
                session.rollback()
            raise _WorkerError(exc) from exc
        finally:
            if session is not None:
                session.close()
            if run_token is not None:
                reset_run_id(run_token)

    def _new_session(self) -> Session:
        if isinstance(self.session_factory, sessionmaker):
            return self.session_factory()
        return self.session_factory()

    def _map_exception(self, exc: BaseException) -> ToolError:
        if isinstance(exc, _WorkerError):
            exc = exc.inner
        if isinstance(exc, CancelledError):
            return ToolError(code="CANCELLED", message="用户已取消。")
        if isinstance(exc, ServiceError):
            return _service_error_as_tool_error(exc)
        if isinstance(exc, ValidationError):
            return ToolError(code="INVALID_ARGUMENTS", message="工具参数不合法。", details=_validation_details(exc))
        if isinstance(exc, TimeoutError):
            return ToolError(code="TIMEOUT", message="工具执行超时。", retryable=True)
        logger.exception("工具执行出现未处理异常", exc_info=exc)
        return ToolError(code="INTERNAL_ERROR", message="工具执行出现内部错误。")

    def _late_callback(self, name: str, stage: str) -> Callable[[Any], None]:
        def callback(fut: Any) -> None:
            try:
                fut.result()
            except BaseException:  # noqa: BLE001 - 迟到结果或取消异常都永远不再回填
                logger.info("迟到工具调用失败：%s (%s)", name, stage)
            else:
                logger.info("迟到工具调用完成（结果已丢弃）：%s (%s)", name, stage)

        return callback

    def _error(self, error: ToolError) -> ToolResult:
        return ToolResult(ok=False, error=error)

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.event_sink is None:
            return
        try:
            self.event_sink(event_type, payload)
        except Exception:  # noqa: BLE001 - 事件失败不影响工具执行
            logger.exception("工具事件写入失败")

    def _emit_finished(
        self, name: str, result: ToolResult, elapsed_ms: int, context: ToolContext
    ) -> None:
        payload: dict[str, Any] = {"name": name, "ok": result.ok, "elapsed_ms": elapsed_ms}
        if context.step is not None:
            payload["step"] = context.step
        if result.error is not None:
            payload["code"] = result.error.code
            payload["retryable"] = result.error.retryable
        self._emit("tool.finished", payload)


@dataclass(frozen=True)
class _Submitted:
    started: threading.Event
    future: Any


class _WorkerError(Exception):
    """跨线程转交原始异常；避免在 worker 中丢失异常类型。"""

    def __init__(self, inner: BaseException):
        super().__init__(str(inner))
        self.inner = inner


# 【权限收敛】按教学模式裁剪模型可见、可调的工具集；例如 compare 模式直接禁用 propose_memory_write，
# 从源头减少跨作者对比时误写学习者记忆的风险（纵深防御：prompt 约束 + 网关白名单双重保险）。
def mode_allows_tool(mode: StudyMode, spec: ToolSpec) -> bool:
    """M15 权限：读工具在所有模式可用；记忆提案工具只在阅读/教学模式可用（compare 不可用）。"""
    if spec.permission == "proposal":
        return mode in {StudyMode.LOCATE, StudyMode.CLOSE_READ, StudyMode.SOCRATIC}
    return True


async def execute_tool(
    runtime: ToolRuntime,
    name: str,
    arguments: dict[str, Any] | None,
    **kwargs: Any,
) -> ToolResult:
    """便捷入口；保留为 M10 的调用点。"""
    return await runtime.execute(name, arguments, **kwargs)


def inspect_handler_arity(spec: ToolSpec) -> int:
    """调试辅助：确认 handler 接受 (session, args, context) 三个参数。"""
    return len(inspect.signature(spec.handler).parameters)


__all__ = [
    "ToolContext",
    "ToolRuntime",
    "ToolSpec",
    "build_default_registry",
    "execute_tool",
    "is_retryable",
]
