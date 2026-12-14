"""上下文与证据 API（DEVELOPMENT_SPEC 14.4、14.4.2，M8）。

- POST /api/v1/context/resolve：`resolve_reading_context` 的确定性 REST 形态；
- GET  /api/v1/blocks/{block_id}/neighbors：`read_neighbors`；
- POST /api/v1/spans：`read_span` 的坐标输入形态，幂等物化 Span；
- POST /api/v1/evidence/packet：由既有 Span 组装按作者分组的 EvidencePacket。

这些端点不调用模型；只有 `POST /spans` 会写 `spans`（经 `app/services/evidence.py`）。
`GET /spans/{span_id}` 仍在 `app/api/books.py`（M3 起已有）。
"""

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.domain.models import (
    BookScope,
    ConceptMentionsResult,
    ContextResolution,
    EvidencePacket,
    NeighborResult,
    ReadingAnchor,
    SpanView,
)
from app.retrieval import context as context_service
from app.services import evidence as evidence_service

router = APIRouter(tags=["context"])


class ResolveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    anchor: ReadingAnchor | None = None
    document_id: str | None = None


class SpanCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: str = Field(min_length=1)
    start: int = Field(ge=0)
    end: int = Field(ge=1)
    source_role: str | None = None


class EvidencePacketBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    span_ids: list[str] = Field(default_factory=list)
    scope: BookScope = Field(default_factory=BookScope)
    anchor: ReadingAnchor | None = None
    missing_author_keys: list[str] = Field(default_factory=list)


class ConceptMentionsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: BookScope = Field(default_factory=BookScope)
    concept: str
    aliases: list[str] = Field(default_factory=list)
    mention_kind: str = "any"
    limit: int = 8


@router.post("/context/resolve", response_model=ContextResolution)
def post_context_resolve(
    body: ResolveBody,
    session: Session = Depends(get_session),  # noqa: B008
):
    return context_service.resolve_reading_context(
        session, anchor=body.anchor, document_id=body.document_id
    )


@router.get("/blocks/{block_id}/neighbors", response_model=NeighborResult)
def read_neighbors(
    block_id: str,
    document_id: str = Query(min_length=1),
    before: int = Query(2, ge=0, le=context_service.MAX_NEIGHBORS),
    after: int = Query(3, ge=0, le=context_service.MAX_NEIGHBORS),
    include_notes: bool = Query(True),
    max_chars: int = Query(
        context_service.DEFAULT_MAX_CHARS, ge=1, le=context_service.MAX_CHARS
    ),
    session: Session = Depends(get_session),  # noqa: B008
):
    return context_service.read_neighbors(
        session,
        document_id=document_id,
        block_id=block_id,
        before=before,
        after=after,
        include_notes=include_notes,
        max_chars=max_chars,
    )


@router.post("/spans", response_model=SpanView)
def materialize_span(
    body: SpanCreateBody,
    session: Session = Depends(get_session),  # noqa: B008
):
    view = evidence_service.read_span(
        session,
        block_id=body.block_id,
        start=body.start,
        end=body.end,
        source_role=body.source_role,
    )
    session.commit()
    return view


@router.post("/context/concept-mentions", response_model=ConceptMentionsResult)
def post_concept_mentions(
    body: ConceptMentionsBody,
    session: Session = Depends(get_session),  # noqa: B008
):
    return context_service.find_concept_mentions(
        session,
        scope=body.scope,
        concept=body.concept,
        aliases=body.aliases,
        mention_kind=body.mention_kind,
        limit=body.limit,
    )


@router.post("/evidence/packet", response_model=EvidencePacket)
def post_evidence_packet(
    body: EvidencePacketBody,
    session: Session = Depends(get_session),  # noqa: B008
):
    return evidence_service.build_evidence_packet(
        session,
        span_ids=body.span_ids,
        scope=body.scope,
        anchor=body.anchor,
        missing_author_keys=body.missing_author_keys,
    )
