"""笔记仓储（EX1，DEVELOPMENT_SPEC 第 6.3、14.8 节）。

笔记是用户工作区，不参与证据门禁；删书时应用层只标记 `source_stale`。
"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.enums import NoteOrigin, NoteStatus
from app.repository.models import Block, Note


def get_note(session: Session, note_id: str) -> Note | None:
    return session.get(Note, note_id)


def list_notes(
    session: Session,
    *,
    document_id: str | None = None,
    work_id: str | None = None,
    block_id: str | None = None,
    section_id: str | None = None,
    status: str | None = None,
    note_type: str | None = None,
    origin: str | None = None,
) -> Sequence[Note]:
    statement = select(Note)
    if document_id:
        statement = statement.where(Note.document_id == document_id)
    if work_id:
        statement = statement.where(Note.work_id == work_id)
    if block_id:
        statement = statement.where(Note.block_id == block_id)
    if section_id:
        # M20（D125）：按 Block 所属章节过滤；source_stale 笔记的 Block 已删除，
        # 自然不出现在章节过滤结果里。
        statement = statement.where(
            Note.block_id.in_(select(Block.id).where(Block.section_id == section_id))
        )
    if status:
        statement = statement.where(Note.status == status)
    if note_type:
        statement = statement.where(Note.note_type == note_type)
    if origin:
        statement = statement.where(Note.origin == origin)
    statement = statement.order_by(Note.created_at.desc(), Note.id)
    return list(session.scalars(statement))


def add_note(session: Session, note: Note) -> Note:
    session.add(note)
    session.flush()
    return note


def archive_note(session: Session, note: Note) -> Note:
    note.status = NoteStatus.ARCHIVED.value
    session.flush()
    return note


def purge_note(session: Session, note: Note) -> None:
    session.delete(note)
    session.flush()


def is_ai_origin(note: Note) -> bool:
    return note.origin == NoteOrigin.AI.value
