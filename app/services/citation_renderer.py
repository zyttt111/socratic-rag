"""CitationRenderer：按已验证的 Span ID 渲染引文（DEVELOPMENT_SPEC 12.2，M13a/v1.11）。

- 只接受已通过 `validate_answer` 的 `span_id`；
- `exact_text` 由 `slice_span` 按坐标从 `blocks.text` 现切，并经 `verify_span` 校验哈希；
- 定位字段缺失保持 `null`（不推断页码）；`edition_label` 缺失为空串；
- 复用 `app/services/evidence.py` 的读取与校验，不另写切片逻辑。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.domain.enums import SourceRole
from app.domain.models import Citation, SpanView
from app.domain.spans import verify_span
from app.importers.base import short_digest
from app.repository import books as books_repo
from app.repository.models import Edition, Span
from app.services import evidence as evidence_service
from app.services.errors import ServiceError

CITATION_ID_PREFIX = "cit_"


def citation_id_for(span_id: str) -> str:
    """确定性 Citation ID：同一 Span 跨 Run 稳定（12.2，v1.11）。"""
    return f"{CITATION_ID_PREFIX}{short_digest(span_id)}"


@dataclass
class SpanInspection:
    """一次 Run 引用 Span 的存在性与完整性（供 validate_answer 判定可修复性）。"""

    known_span_ids: set[str] = field(default_factory=set)
    integrity: dict[str, bool] = field(default_factory=dict)


def inspect_spans(session: Session, span_ids: list[str]) -> SpanInspection:
    """检查 Span 是否在库、坐标与哈希是否与当前原文一致。"""
    inspection = SpanInspection()
    for span_id in span_ids:
        span = session.get(Span, span_id)
        if span is None:
            continue
        inspection.known_span_ids.add(span_id)
        block = books_repo.get_block(session, span.block_id)
        ok = block is not None and verify_span(block.text, span.start, span.end, span.quote_hash)
        inspection.integrity[span_id] = ok
    return inspection


def _edition_label(edition: Edition | None) -> str:
    if edition is None:
        return ""
    parts = [part for part in (edition.translator, edition.publisher, edition.pub_date) if part]
    return " · ".join(parts)


def _locator_field(view: SpanView, key: str) -> str | None:
    value = (view.source_locator or {}).get(key)
    return value if isinstance(value, str) and value else None


def render_citations(session: Session, span_ids: list[str]) -> list[Citation]:
    """按输入顺序去重渲染 Citation；未知或校验失败返回显式 ServiceError。"""
    citations: list[Citation] = []
    seen: set[str] = set()
    for span_id in span_ids:
        if span_id in seen:
            continue
        seen.add(span_id)
        span = session.get(Span, span_id)
        if span is None:
            raise ServiceError(
                "SPAN_NOT_FOUND", "无法找到对应原文证据。", 404, {"span_id": span_id}
            )
        view = evidence_service.span_view(session, span)
        block = books_repo.get_block(session, span.block_id)
        if block is None:
            raise ServiceError(
                "SPAN_NOT_FOUND", "证据所属段落缺失。", 404, {"span_id": span_id}
            )
        context = evidence_service.load_block_context(session, [block]).get(block.id)
        work_title = context.work_title if context else ""
        edition = context.edition if context else None
        citations.append(
            Citation(
                citation_id=citation_id_for(view.span_id),
                span_id=view.span_id,
                exact_text=view.exact_text,
                work_title=work_title,
                edition_label=_edition_label(edition),
                section_path=list(view.section_path),
                block_id=view.block_id,
                source_role=SourceRole(view.source_role),
                printed_page=_locator_field(view, "printed_page"),
                canonical_reference=_locator_field(view, "canonical_reference"),
            )
        )
    return citations


__all__ = [
    "CITATION_ID_PREFIX",
    "SpanInspection",
    "citation_id_for",
    "inspect_spans",
    "render_citations",
]
