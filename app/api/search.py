"""检索 API（DEVELOPMENT_SPEC 14.4.1，M6/M7）。

- POST /api/v1/search/exact：按 `BookScope` 的只读精确检索；
- POST /api/v1/search/semantic：语义检索（整 Block 候选 + 语义排名）；
- POST /api/v1/search/hybrid：RRF 合并；Embedding 不可用时降级镜标注；
- 索引重建在 `/documents/{id}/reindex`（见 app/api/books.py）。

返回结构由 Pydantic 约束；检索本身不写库。
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.config import get_settings
from app.domain.models import BookScope, ExactSearchResult, SearchResult
from app.services import search as search_service

router = APIRouter(tags=["search"])


class _SearchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    scope: BookScope = Field(default_factory=BookScope)
    limit: int | None = None
    exclude_block_ids: list[str] = Field(default_factory=list)


class ExactSearchBody(_SearchBody):
    pass


class SemanticSearchBody(_SearchBody):
    pass


class HybridSearchBody(_SearchBody):
    pass


def _limit(body: _SearchBody) -> int:
    return body.limit if body.limit is not None else get_settings().retrieval_limit


@router.post("/search/exact", response_model=ExactSearchResult)
def post_search_exact(
    body: ExactSearchBody,
    session: Session = Depends(get_session),  # noqa: B008
):
    return search_service.search_exact(
        session, scope=body.scope, query=body.query, limit=_limit(body)
    )


@router.post("/search/semantic", response_model=SearchResult)
def post_search_semantic(
    body: SemanticSearchBody,
    session: Session = Depends(get_session),  # noqa: B008
):
    return search_service.search_semantic(
        session,
        scope=body.scope,
        query=body.query,
        limit=_limit(body),
        exclude_block_ids=body.exclude_block_ids or None,
    )


@router.post("/search/hybrid", response_model=SearchResult)
def post_search_hybrid(
    body: HybridSearchBody,
    session: Session = Depends(get_session),  # noqa: B008
):
    return search_service.search_hybrid(
        session, scope=body.scope, query=body.query, limit=_limit(body)
    )
