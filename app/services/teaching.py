"""教学策略确定性规则（DEVELOPMENT_SPEC 12.3–12.4，M14/v1.13）。

- `locate` / `close_read` / `socratic` / `compare` 的模式差异由 prompt + 本模块的确定性
  规则共同保证；
- Socratic 的 `hint_level` 跨轮次持久、每次只提升一级；用户明确说“直接解释”时退出；
- Close Read 不续编：当前段落之后没有后续原文时必须拒绝生成“下一段”；
- Compare 需要点名作者，缺失作者进入 missing_authors，不借用他人证据；
- 本模块不调用模型、不写库；校验错误由 `app/agent/output.py` 产生。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.enums import DocumentStatus, StudyMode
from app.domain.models import ReadingAnchor
from app.repository.models import Block, Document, Edition, StudyRun, Work

SOCRATIC_HINT_MIN = 0
SOCRATIC_HINT_MAX = 4
BODY_BLOCK_TYPES = ("paragraph", "heading", "quote")


@dataclass(frozen=True)
class TeachingValidationContext:
    """确定性校验需要的教学模式上下文（由服务层组装，不信任模型）。"""

    hint_level: int | None = None
    socratic_exited: bool = False
    continuation_requested: bool = False
    next_passage_available: bool = True
    next_block_id: str | None = None
    requested_authors: tuple[str, ...] = ()

# 明确请求直接解释 → 退出苏格拉底模式（12.3）。
# 【苏格拉底退出与提示级别关键词】用户说“直接解释/直接给答案”等明确短语时立即退出提问引导；
# “下一段/继续/后文”等短语用来识别用户是否在请求精读推进。
SOCRATIC_EXIT_PHRASES = (
    "直接解释",
    "直接讲解",
    "直接告诉我",
    "直接给答案",
    "直接说答案",
    "不要提示",
    "别提示",
    "不用提示",
)

# 要求“继续下一段/后续原文”的显式表达（close_read 不续编规则）。
CONTINUATION_PHRASES = (
    "下一段",
    "接下来",
    "继续",
    "后文",
    "后续",
    "往下",
    "后面一段",
)


def is_socratic_exit_request(query: str) -> bool:
    return any(phrase in (query or "") for phrase in SOCRATIC_EXIT_PHRASES)


def is_continuation_request(query: str) -> bool:
    return any(phrase in (query or "") for phrase in CONTINUATION_PHRASES)


# 【hint_level 状态机 0~4】首次回合为 0；之后每次请求自然 +1，封顶 4；一旦退出或明确请求直接解释则直接到 4 并标记 socratic_exited。
# 【防作弊】hint_level 权威值由后端根据该会话历史 Run 推导，客户端传来的 hint_level 不能跳级（防止恶意前端一上来要 level=4 答案）。
def resolve_socratic_hint(
    *,
    previous_hint_level: int | None,
    requested_hint_level: int | None,
    query: str,
    previously_exited: bool = False,
) -> tuple[int, bool]:
    """计算本次 Run 的权威 `(hint_level, socratic_exited)`。

    规则（spec 12.3 / 11.1）：
    - 首次回合为 0；之后每次自然前进一级，最多 4；
    - 后端按历史 Run 推导出的自然级别是权威值，客户端 `client_context.hint_level`
      不能重置或跳过级别（跨轮次持久，每次只升一级）；
    - 用户明确说“直接解释”（或此前已退出）→ `hint_level=4` 且 `socratic_exited=True`。
    """
    if previously_exited or is_socratic_exit_request(query):
        return SOCRATIC_HINT_MAX, True
    if previous_hint_level is None:
        return SOCRATIC_HINT_MIN, False
    return min(SOCRATIC_HINT_MAX, max(SOCRATIC_HINT_MIN, previous_hint_level) + 1), False


def socratic_state_from_session(
    session: Session, session_id: str, *, exclude_run_id: str | None = None
) -> tuple[int | None, bool]:
    """从同一会话的历史 Run 推导 Socratic 的 `(previous_hint_level, exited)`。"""
    runs = list(
        session.scalars(select(StudyRun).where(StudyRun.session_id == session_id)).all()
    )
    previous: int | None = None
    exited = False
    for run in runs:
        if exclude_run_id is not None and run.id == exclude_run_id:
            continue
        request = run.request_json or {}
        if str(request.get("mode") or "") != StudyMode.SOCRATIC.value:
            continue
        client_context = dict(request.get("client_context") or {})
        if client_context.get("socratic_exited"):
            exited = True
        final_payload = run.final_payload or {}
        teaching = final_payload.get("teaching") if isinstance(final_payload, dict) else None
        if isinstance(teaching, dict):
            if teaching.get("socratic_exited"):
                exited = True
            hint = teaching.get("hint_level")
            if isinstance(hint, int):
                previous = hint if previous is None else max(previous, hint)
    return previous, exited


def close_read_next_block_id(
    session: Session, anchor: ReadingAnchor | None
) -> str | None:
    """当前 Anchor 段落之后同文档、同 source_role 的下一个有效正文 Block ID。"""
    if anchor is None:
        return None
    block = session.get(Block, anchor.block_id)
    if block is None or block.document_id != anchor.document_id:
        return None
    next_block_id = session.scalar(
        select(Block.id)
        .where(
            Block.document_id == block.document_id,
            Block.block_type.in_(BODY_BLOCK_TYPES),
            Block.source_role == block.source_role,
            Block.reading_order > block.reading_order,
        )
        .order_by(Block.reading_order)
        .limit(1)
    )
    return str(next_block_id) if next_block_id is not None else None


def close_read_next_passage(session: Session, anchor: ReadingAnchor | None) -> bool:
    """当前 Anchor 段落之后是否还有同文档、同 source_role 的有效正文 Block。"""
    return close_read_next_block_id(session, anchor) is not None


# 【服务端权威教学上下文】每次 Run 启动前在服务端算好：Socratic 算 hint_level，Close Read 查同文档同 source_role 的下一正文 Block，
# Compare 记录点名作者。传进 Loop 上下文与最终校验器，形成前后一致的双保险。
def teaching_context_for_run(
    session: Session,
    *,
    mode: StudyMode,
    query: str,
    anchor: ReadingAnchor | None,
    scope: Any,
    session_id: str,
    client_context: dict[str, Any] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """由服务端确定性派生本次 Run 的教学上下文（不信任客户端字段）。

    - socratic：hint_level 跨轮次持久，每次只提升一级；明确说“直接解释”退出；
    - close_read：记录是否有后续原文与用户是否要求续编；
    - compare：记录点名作者（scope.author_keys）。
    """
    context = dict(client_context or {})
    if mode == StudyMode.SOCRATIC:
        previous, exited = socratic_state_from_session(
            session, session_id, exclude_run_id=run_id
        )
        level, exited = resolve_socratic_hint(
            previous_hint_level=previous,
            requested_hint_level=context.get("hint_level"),
            query=query,
            previously_exited=exited,
        )
        return {"hint_level": level, "socratic_exited": exited}
    if mode == StudyMode.CLOSE_READ:
        next_block_id = close_read_next_block_id(session, anchor)
        return {
            "continuation_requested": is_continuation_request(query),
            "next_passage_available": next_block_id is not None,
            "next_block_id": next_block_id,
        }
    if mode == StudyMode.COMPARE:
        author_keys = getattr(scope, "author_keys", None)
        if author_keys is None and isinstance(scope, dict):
            author_keys = scope.get("author_keys")
        return {"requested_authors": list(author_keys or [])}
    return {}


def validation_context_from(teaching_context: dict[str, Any] | None) -> TeachingValidationContext:
    data = dict(teaching_context or {})
    hint = data.get("hint_level")
    return TeachingValidationContext(
        hint_level=hint if isinstance(hint, int) and not isinstance(hint, bool) else None,
        socratic_exited=bool(data.get("socratic_exited")),
        continuation_requested=bool(data.get("continuation_requested")),
        next_passage_available=bool(data.get("next_passage_available", True)),
        next_block_id=data.get("next_block_id"),
        requested_authors=tuple(data.get("requested_authors") or ()),
    )


def available_authors(session: Session) -> list[dict[str, str]]:
    """书库中有 ready 文档的作者键与展示名（compare 未点名作者时的可选列表）。"""
    rows = session.execute(
        select(Work.author_key, Work.author)
        .join(Edition, Edition.work_id == Work.id)
        .join(Document, Document.edition_id == Edition.id)
        .where(
            Document.status == DocumentStatus.READY.value,
            Work.author_key.is_not(None),
            Work.author_key != "",
        )
        .order_by(Work.author_key)
    ).all()
    seen: dict[str, str] = {}
    for author_key, author_name in rows:
        key = str(author_key or "")
        if not key:
            continue
        if key not in seen or (not seen[key] and author_name):
            seen[key] = str(author_name or "")
    return [
        {"author_key": key, "author_name": name}
        for key, name in sorted(seen.items(), key=lambda item: (item[1] or item[0], item[0]))
    ]


def missing_authors_from_packets(evidence_packets: list[Any]) -> list[str]:
    """点名作者中本次没有证据（not_in_library / no_relevant_passage）的作者键。"""
    missing: list[str] = []
    for packet in evidence_packets:
        groups = packet.groups if hasattr(packet, "groups") else (packet.get("groups") or [])
        for group in groups:
            author_key = group.author_key if hasattr(group, "author_key") else group.get("author_key")
            coverage = group.coverage if hasattr(group, "coverage") else group.get("coverage")
            items = group.items if hasattr(group, "items") else (group.get("items") or [])
            if author_key and coverage != "found" and not items and author_key not in missing:
                missing.append(str(author_key))
        extra = (
            packet.missing_authors
            if hasattr(packet, "missing_authors")
            else (packet.get("missing_authors") or [])
        )
        for key in extra:
            if key and key not in missing:
                missing.append(str(key))
    return missing


def build_teaching(
    mode: StudyMode,
    *,
    hint_level: int | None = None,
    socratic_exited: bool = False,
    close_read_next_available: bool | None = None,
    requested_authors: list[str] | None = None,
    missing_authors: list[str] | None = None,
) -> dict[str, Any] | None:
    """12.1 的 `teaching` 对象（locate 保持 null，兼容 M13a 契约）。"""
    if mode == StudyMode.LOCATE:
        return None
    if mode == StudyMode.SOCRATIC:
        level = SOCRATIC_HINT_MIN if hint_level is None else max(
            SOCRATIC_HINT_MIN, min(SOCRATIC_HINT_MAX, int(hint_level))
        )
        return {
            "mode": StudyMode.SOCRATIC.value,
            "hint_level": level,
            "next_hint_level": (
                SOCRATIC_HINT_MAX
                if socratic_exited
                else min(SOCRATIC_HINT_MAX, level + 1)
            ),
            "socratic_exited": bool(socratic_exited),
        }
    if mode == StudyMode.CLOSE_READ:
        return {
            "mode": StudyMode.CLOSE_READ.value,
            "next_passage_available": bool(close_read_next_available),
        }
    if mode == StudyMode.COMPARE:
        return {
            "mode": StudyMode.COMPARE.value,
            "requested_authors": list(requested_authors or []),
            "missing_authors": list(missing_authors or []),
        }
    return None


__all__ = [
    "BODY_BLOCK_TYPES",
    "TeachingValidationContext",
    "CONTINUATION_PHRASES",
    "close_read_next_block_id",
    "SOCRATIC_EXIT_PHRASES",
    "SOCRATIC_HINT_MAX",
    "SOCRATIC_HINT_MIN",
    "available_authors",
    "build_teaching",
    "close_read_next_passage",
    "is_continuation_request",
    "is_socratic_exit_request",
    "missing_authors_from_packets",
    "resolve_socratic_hint",
    "socratic_state_from_session",
    "teaching_context_for_run",
    "validation_context_from",
]
