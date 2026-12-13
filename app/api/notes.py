"""笔记 API（EX1，DEVELOPMENT_SPEC 14.8 节）。"""

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.repository import notes as notes_repo
from app.services import notes as notes_service
from app.services.errors import ServiceError

router = APIRouter(prefix="/notes", tags=["notes"])


class NoteCreate(BaseModel):
    document_id: str = Field(min_length=1)
    block_id: str = Field(min_length=1)
    work_id: str | None = None
    selection_start: int | None = Field(default=None, ge=0)
    selection_end: int | None = Field(default=None, ge=1)
    note_type: str = "annotation"
    origin: str = "user"
    body_md: str = Field(min_length=1)
    source_run_id: str | None = None
    source_span_ids: list[str] = Field(default_factory=list)


class NotePatch(BaseModel):
    body_md: str | None = Field(default=None, min_length=1)
    note_type: str | None = None
    status: str | None = None


@router.get("")
def list_notes(
    document_id: str | None = None,
    work_id: str | None = None,
    block_id: str | None = None,
    status: str | None = None,
    note_type: str | None = None,
    origin: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    session: Session = Depends(get_session),  # noqa: B008
):
    rows = notes_repo.list_notes(
        session,
        document_id=document_id,
        work_id=work_id,
        block_id=block_id,
        status=status,
        note_type=note_type,
        origin=origin,
    )
    return {
        "items": [notes_service.serialize_note(note) for note in rows[:limit]],
        "total": len(rows),
    }


@router.post("", status_code=201)
def create_note(
    body: NoteCreate,
    session: Session = Depends(get_session),  # noqa: B008
):
    note = notes_service.create_note(
        session,
        document_id=body.document_id,
        block_id=body.block_id,
        work_id=body.work_id,
        selection_start=body.selection_start,
        selection_end=body.selection_end,
        note_type=body.note_type,
        origin=body.origin,
        body_md=body.body_md,
        source_run_id=body.source_run_id,
        source_span_ids=body.source_span_ids,
    )
    session.commit()
    return notes_service.serialize_note(note)


@router.get("/{note_id}")
def read_note(note_id: str, session: Session = Depends(get_session)):  # noqa: B008
    note = notes_repo.get_note(session, note_id)
    if note is None:
        raise ServiceError("DOCUMENT_NOT_FOUND", "笔记不存在。", 404)
    return notes_service.serialize_note(note)


@router.patch("/{note_id}")
def patch_note(
    note_id: str,
    body: NotePatch,
    session: Session = Depends(get_session),  # noqa: B008
):
    note = notes_repo.get_note(session, note_id)
    if note is None:
        raise ServiceError("DOCUMENT_NOT_FOUND", "笔记不存在。", 404)
    if not body.model_dump(exclude_none=True):
        raise ServiceError("INVALID_ARGUMENTS", "没有可更新的字段。", 422)
    note = notes_service.patch_note(
        session, note, body_md=body.body_md, note_type=body.note_type, status=body.status
    )
    session.commit()
    return notes_service.serialize_note(note)


@router.delete("/{note_id}")
def delete_note(
    note_id: str,
    purge: bool = False,
    session: Session = Depends(get_session),  # noqa: B008
):
    note = notes_repo.get_note(session, note_id)
    if note is None:
        raise ServiceError("DOCUMENT_NOT_FOUND", "笔记不存在。", 404)
    result = notes_service.delete_note(session, note, purge=purge)
    session.commit()
    return result
