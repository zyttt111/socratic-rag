"""笔记服务：锚点校验与 CRUD（EX1，DEVELOPMENT_SPEC 6.3、14.8 节）。

锚点规则与 Span 共用 `app/domain/spans.py` 的坐标边界，不另写一套偏移逻辑。
笔记不参与证据门禁，不能被当作原文引文。
"""

import time

from sqlalchemy.orm import Session

from app.domain.enums import NoteOrigin, NoteStatus, NoteType
from app.domain.spans import slice_span
from app.importers.base import short_digest
from app.repository import books as books_repo
from app.repository import notes as notes_repo
from app.repository.models import Block, Document, Note
from app.services.errors import ServiceError


def _note_id(block_id: str, origin: str) -> str:
    return f"note_{short_digest(block_id, origin, str(time.time_ns()))}"


def validate_anchor(
    session: Session,
    *,
    document_id: str,
    block_id: str,
    selection_start: int | None,
    selection_end: int | None,
) -> Block:
    """校验 Block 属于文档，且偏移在 Block 文本内（spec 6.3 笔记锚点不变量）。"""
    document = session.get(Document, document_id)
    if document is None:
        raise ServiceError("DOCUMENT_NOT_FOUND", "文档不存在。", 404)
    block = session.get(Block, block_id)
    if block is None or block.document_id != document_id:
        raise ServiceError("INVALID_ARGUMENTS", "笔记锚点 Block 不属于该文档。", 422)

    if (selection_start is None) != (selection_end is None):
        raise ServiceError("INVALID_ARGUMENTS", "选区偏移必须同时给出或同时为空。", 422)
    if selection_start is not None and selection_end is not None:
        try:
            slice_span(block.text, selection_start, selection_end)
        except ValueError as exc:
            raise ServiceError("INVALID_ARGUMENTS", f"选区偏移不合法：{exc}", 422) from exc
    return block


def create_note(
    session: Session,
    *,
    document_id: str,
    block_id: str,
    work_id: str | None,
    selection_start: int | None,
    selection_end: int | None,
    note_type: str,
    origin: str,
    body_md: str,
    source_run_id: str | None,
    source_span_ids: list[str] | None,
) -> Note:
    if note_type not in {t.value for t in NoteType}:
        raise ServiceError("INVALID_ARGUMENTS", f"未知笔记类型：{note_type}", 422)
    if origin not in {o.value for o in NoteOrigin}:
        raise ServiceError("INVALID_ARGUMENTS", f"未知笔记来源：{origin}", 422)
    if not body_md.strip():
        raise ServiceError("INVALID_ARGUMENTS", "笔记正文不能为空。", 422)

    block = validate_anchor(
        session,
        document_id=document_id,
        block_id=block_id,
        selection_start=selection_start,
        selection_end=selection_end,
    )
    derived_work_id = books_repo.work_id_for_document(session, document_id)
    if work_id is not None and derived_work_id is not None and work_id != derived_work_id:
        raise ServiceError("INVALID_ARGUMENTS", "work_id 与文档归属不一致。", 422)
    work_id = derived_work_id
    spans = list(source_span_ids or [])
    if origin == NoteOrigin.AI.value:
        if not source_run_id:
            raise ServiceError(
                "INVALID_ARGUMENTS", "AI 来源笔记必须提供 source_run_id。", 422
            )
        if not spans:
            raise ServiceError(
                "INVALID_ARGUMENTS", "AI 来源笔记必须提供 source_span_ids。", 422
            )

    note = Note(
        id=_note_id(block.id, origin),
        document_id=document_id,
        work_id=work_id,
        block_id=block.id,
        selection_start=selection_start,
        selection_end=selection_end,
        note_type=note_type,
        origin=origin,
        body_md=body_md,
        source_run_id=source_run_id,
        source_span_ids=spans or None,
        status=NoteStatus.ACTIVE.value,
        revision=1,
    )
    return notes_repo.add_note(session, note)


def patch_note(
    session: Session,
    note: Note,
    *,
    body_md: str | None,
    note_type: str | None,
    status: str | None,
) -> Note:
    if note_type is not None:
        if note_type not in {t.value for t in NoteType}:
            raise ServiceError("INVALID_ARGUMENTS", f"未知笔记类型：{note_type}", 422)
        note.note_type = note_type
    if status is not None:
        if status not in {s.value for s in NoteStatus}:
            raise ServiceError("INVALID_ARGUMENTS", f"未知笔记状态：{status}", 422)
        note.status = status
    if body_md is not None:
        if not body_md.strip():
            raise ServiceError("INVALID_ARGUMENTS", "笔记正文不能为空。", 422)
        note.body_md = body_md
        note.revision += 1
    session.flush()
    return note


def delete_note(session: Session, note: Note, *, purge: bool) -> dict:
    if purge:
        notes_repo.purge_note(session, note)
        return {"note_id": note.id, "purged": True, "status": None}
    notes_repo.archive_note(session, note)
    return {"note_id": note.id, "purged": False, "status": note.status}


def serialize_note(note: Note) -> dict:
    return {
        "id": note.id,
        "document_id": note.document_id,
        "work_id": note.work_id,
        "block_id": note.block_id,
        "selection_start": note.selection_start,
        "selection_end": note.selection_end,
        "note_type": note.note_type,
        "origin": note.origin,
        "body_md": note.body_md,
        "source_run_id": note.source_run_id,
        "source_span_ids": note.source_span_ids or [],
        "status": note.status,
        "revision": note.revision,
        "created_at": note.created_at.isoformat() if note.created_at else None,
        "updated_at": note.updated_at.isoformat() if note.updated_at else None,
    }
