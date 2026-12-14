"""精确检索 API（DEVELOPMENT_SPEC 14.4.1，M6）。

- POST /api/v1/search/exact：按 `BookScope` 的只读精确检索；
- 索引重建在 `/documents/{id}/reindex`（见 app/api/books.py）。

返回结构由 `ExactSearchResult` / `RetrievalHit`（Pydantic）约束；搜索本身不写库。
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.config import get_settings
from app.domain.models import BookScope, ExactSearchResult
from app.services import search as search_service

router = APIRouter(tags=["search"])


class ExactSearchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    scope: BookScope = Field(default_factory=BookScope)
    limit: int | None = None


@router.post("/search/exact", response_model=ExactSearchResult)
def post_search_exact(
    body: ExactSearchBody,
    session: Session = Depends(get_session),  # noqa: B008
):
    limit = body.limit if body.limit is not None else get_settings().retrieval_limit
    return search_service.search_exact(
        session, scope=body.scope, query=body.query, limit=limit
    )
