"""概念与记忆 API（M15，DEVELOPMENT_SPEC 14.7，v1.14）。

端点：
- GET  /concepts、GET /concepts/{id}
- GET  /memory-proposals、POST /memory-proposals/{id}/{approve,reject,cancel}
- GET  /memories、POST /memories、PATCH /memories/{id}、POST /memories/{id}/revoke
- GET  /export

所有写操作都经由 `app/services/memory.py`；Pending / Rejected / Revoked 不进入召回。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.domain.memory import WRITABLE_MEMORY_TYPES
from app.repository import memory as memory_repo
from app.services import export as export_service
from app.services import memory as memory_service
from app.services.errors import ServiceError

router = APIRouter(tags=["memory"])


class ApproveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edited_payload: dict[str, Any] | None = None


class MemoryCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memory_type: str = Field(min_length=1)
    payload: dict[str, Any]
    scope_work_id: str | None = None
    scope_document_id: str | None = None
    source_note_id: str | None = None
    evidence_span_ids: list[str] = Field(default_factory=list)


class MemoryPatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payload: dict[str, Any]


class RevokeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = None


# ---------------------------------------------------------------------------
# 概念
# ---------------------------------------------------------------------------


@router.get("/concepts")
def list_concepts(
    work_id: str | None = None,
    session: Session = Depends(get_session),  # noqa: B008
):
    rows = memory_repo.list_concepts(session, work_id=work_id)
    return {
        "items": [memory_service.serialize_concept(session, row) for row in rows],
        "total": len(rows),
    }


@router.get("/concepts/{concept_id}")
def read_concept(
    concept_id: str,
    session: Session = Depends(get_session),  # noqa: B008
):
    row = memory_service.require_concept(session, concept_id)
    return memory_service.serialize_concept(session, row)


# ---------------------------------------------------------------------------
# 提案
# ---------------------------------------------------------------------------


@router.get("/memory-proposals")
def list_proposals(
    status: str | None = "pending",
    run_id: str | None = None,
    memory_type: str | None = None,
    scope_work_id: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    session: Session = Depends(get_session),  # noqa: B008
):
    rows = memory_repo.list_proposals(
        session,
        status=status or None,
        run_id=run_id,
        memory_type=memory_type,
        scope_work_id=scope_work_id,
        limit=limit,
    )
    return {
        "items": [memory_service.serialize_proposal(session, row) for row in rows],
        "total": len(rows),
    }


@router.post("/memory-proposals/{proposal_id}/approve")
def approve_proposal(
    proposal_id: str,
    body: ApproveBody | None = None,
    session: Session = Depends(get_session),  # noqa: B008
):
    edited = body.edited_payload if body is not None else None
    proposal, memory = memory_service.approve_proposal(
        session, proposal_id, edited_payload=edited
    )
    session.commit()
    return {
        "proposal": memory_service.serialize_proposal(session, proposal),
        "memory": memory_service.serialize_memory(session, memory),
    }


@router.post("/memory-proposals/{proposal_id}/reject")
def reject_proposal(
    proposal_id: str,
    session: Session = Depends(get_session),  # noqa: B008
):
    proposal = memory_service.reject_proposal(session, proposal_id)
    session.commit()
    return {"proposal": memory_service.serialize_proposal(session, proposal)}


@router.post("/memory-proposals/{proposal_id}/cancel")
def cancel_proposal(
    proposal_id: str,
    session: Session = Depends(get_session),  # noqa: B008
):
    proposal = memory_service.cancel_proposal(session, proposal_id)
    session.commit()
    return {"proposal": memory_service.serialize_proposal(session, proposal)}


# ---------------------------------------------------------------------------
# 记忆
# ---------------------------------------------------------------------------


@router.get("/memories")
def list_memories(
    memory_type: str | None = None,
    status: str | None = None,
    work_id: str | None = None,
    concept_id: str | None = None,
    include_global: bool = False,
    limit: int = Query(200, ge=1, le=500),
    session: Session = Depends(get_session),  # noqa: B008
):
    rows = memory_repo.list_memories(
        session,
        memory_type=memory_type,
        status=status or None,
        scope_work_id=work_id,
        concept_id=concept_id,
        include_global=include_global,
        limit=limit,
    )
    return {
        "items": [memory_service.serialize_memory(session, row) for row in rows],
        "total": len(rows),
    }


@router.post("/memories", status_code=201)
def create_memory(
    body: MemoryCreateBody,
    session: Session = Depends(get_session),  # noqa: B008
):
    if body.memory_type not in WRITABLE_MEMORY_TYPES:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"未知或不支持创建的 memory_type：{body.memory_type}",
            422,
            {"reason": "invalid_memory_type", "memory_type": body.memory_type},
        )
    evidence = [
        {"span_id": span_id, "status": "active"} for span_id in body.evidence_span_ids
    ]
    row = memory_service.create_memory(
        session,
        memory_type=body.memory_type,
        payload=body.payload,
        scope_work_id=body.scope_work_id,
        scope_document_id=body.scope_document_id,
        source_note_id=body.source_note_id,
        evidence=evidence,
    )
    session.commit()
    return memory_service.serialize_memory(session, row)


@router.patch("/memories/{memory_id}")
def revise_memory(
    memory_id: str,
    body: MemoryPatchBody,
    session: Session = Depends(get_session),  # noqa: B008
):
    new_row = memory_service.revise_memory(session, memory_id, body.payload)
    session.commit()
    old = memory_repo.get_memory(session, memory_id)
    return {
        "memory": memory_service.serialize_memory(session, new_row),
        "superseded": memory_service.serialize_memory(session, old) if old else None,
    }


@router.post("/memories/{memory_id}/revoke")
def revoke_memory(
    memory_id: str,
    body: RevokeBody | None = None,
    session: Session = Depends(get_session),  # noqa: B008
):
    row = memory_service.revoke_memory(
        session, memory_id, reason=body.reason if body is not None else None
    )
    session.commit()
    return memory_service.serialize_memory(session, row)


# ---------------------------------------------------------------------------
# 导出（spec 14.7、18.4）
# ---------------------------------------------------------------------------


@router.get("/export")
def export_data(
    format: str = "json",
    include_history: bool = False,
    session: Session = Depends(get_session),  # noqa: B008
):
    """导出学习数据（14.7、18.4、M20）：默认 JSON；`format=markdown` 返回分层 Markdown。"""
    fmt = (format or "json").strip().lower()
    if fmt not in export_service.SUPPORTED_EXPORT_FORMATS:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"不支持的导出格式：{format}",
            422,
            {"reason": "invalid_format", "format": format},
        )
    payload = export_service.export_payload(session, include_history=include_history)
    if fmt == "markdown":
        body = export_service.render_markdown(payload, include_history=include_history)
        return Response(content=body, media_type="text/markdown; charset=utf-8")
    return payload
