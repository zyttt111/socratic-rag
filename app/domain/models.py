"""领域模型：Pydantic 契约（DEVELOPMENT_SPEC 第 6.2、8.4、12.1、13.3 节）。

这些模型是 API、工具与 LLM 结构化输出的共同校验来源，不直接映射数据库。
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.domain.enums import AnswerStatus, ClaimType, SourceRole


class RetrievalHit(BaseModel):
    """检索候选（spec 8.2、10.3，M6）。

    `span_id` 固定为 None：M6 不持久化 Span；`exact_text` 由 Repository 按
    `block.text[match_start:match_end]` 切片，不来自 FTS 影子文本。
    """

    block_id: str
    span_id: str | None = None
    document_id: str
    author_key: str = ""
    section_path: list[str] = Field(default_factory=list)
    section_path_source: Literal["toc", "flat"] = "toc"
    block_type: str
    source_role: SourceRole
    match_start: int = Field(ge=0)
    match_end: int = Field(ge=0)
    exact_text: str
    exact_rank: int | None = None  # 语义命中可为空；M6 精确命中必填
    semantic_rank: int | None = None
    combined_score: float
    matched_terms: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_range(self) -> "RetrievalHit":
        if self.match_start >= self.match_end:
            raise ValueError("match_start must be < match_end")
        return self


class ExactSearchResult(BaseModel):
    """M6 精确检索响应（spec 14.4.1）。"""

    ok: bool = True
    query: str
    items: list[RetrievalHit] = Field(default_factory=list)
    partial_index: bool = False
    skipped_document_ids: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class SearchResult(BaseModel):
    """M7 语义／Hybrid 检索响应（spec 8.2.1、14.4.1）。"""

    ok: bool = True
    query: str
    mode: Literal["semantic", "hybrid", "exact"] = "semantic"
    items: list[RetrievalHit] = Field(default_factory=list)
    partial_index: bool = False
    skipped_document_ids: list[str] = Field(default_factory=list)
    degraded_reason: str | None = None
    notes: list[str] = Field(default_factory=list)


class EvidenceSpan(BaseModel):
    id: str
    document_id: str
    block_id: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    quote_hash: str
    source_role: SourceRole = SourceRole.PRIMARY_TEXT

    @model_validator(mode="after")
    def _check_offsets(self) -> "EvidenceSpan":
        if self.start >= self.end:
            raise ValueError("span start must be < span end")
        return self


class ReadingAnchor(BaseModel):
    work_id: str
    edition_id: str
    document_id: str
    section_id: str
    block_id: str
    selection_start: int | None = None
    selection_end: int | None = None

    @model_validator(mode="after")
    def _check_selection(self) -> "ReadingAnchor":
        if (self.selection_start is None) != (self.selection_end is None):
            raise ValueError("selection_start and selection_end must both be set or both be null")
        return self


class AnchorCandidate(BaseModel):
    """消歧候选：只给定位信息，不携带 Block 原文（spec 10.2）。"""

    work_id: str | None = None
    work_title: str | None = None
    document_id: str | None = None
    section_id: str | None = None
    block_id: str | None = None
    section_path: list[str] = Field(default_factory=list)


class SpanView(BaseModel):
    """`read_span` 输出（spec 10.5）：`exact_text` 由后端按坐标现切。"""

    span_id: str
    block_id: str
    document_id: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    exact_text: str
    quote_hash: str
    source_role: SourceRole
    section_id: str | None = None
    section_path: list[str] = Field(default_factory=list)
    section_path_source: Literal["toc", "flat"] = "toc"
    source_locator: dict[str, Any] = Field(default_factory=dict)
    integrity_ok: bool = True

    @model_validator(mode="after")
    def _check_range(self) -> "SpanView":
        if self.start >= self.end:
            raise ValueError("span start must be < span end")
        return self


class NeighborBlock(BaseModel):
    block_id: str
    reading_order: int
    block_type: str
    source_role: SourceRole
    text: str
    is_anchor: bool = False
    span_ids: list[str] = Field(default_factory=list)


class NeighborNote(BaseModel):
    note_id: str
    block_id: str
    note_type: str
    origin: str
    status: str
    body_md: str
    selection_start: int | None = None
    selection_end: int | None = None


class NeighborResult(BaseModel):
    """`read_neighbors` 输出（spec 10.6、14.4.2）。"""

    ok: bool = True
    document_id: str
    section_id: str | None = None
    section_path: list[str] = Field(default_factory=list)
    section_path_source: Literal["toc", "flat"] = "toc"
    anchor_block_id: str
    blocks: list[NeighborBlock] = Field(default_factory=list)
    notes: list[NeighborNote] = Field(default_factory=list)
    truncated: bool = False
    has_more_before: bool = False
    has_more_after: bool = False
    messages: list[str] = Field(default_factory=list)


class ConceptMention(BaseModel):
    """`find_concept_mentions` 候选（P0 只做候选，不写概念表，spec 10.7）。"""

    block_id: str
    document_id: str
    author_key: str = ""
    section_path: list[str] = Field(default_factory=list)
    match_start: int = Field(ge=0)
    match_end: int = Field(ge=0)
    exact_text: str
    matched_term: str
    mention_kind: Literal["occurrence", "definition_candidate", "qualification"]
    verification_status: Literal["candidate"] = "candidate"


class ConceptMentionsResult(BaseModel):
    ok: bool = True
    concept: str
    items: list[ConceptMention] = Field(default_factory=list)
    truncated: bool = False
    notes: list[str] = Field(default_factory=list)


class AuthorRef(BaseModel):
    """作者维度（spec 6.2）。`key` 为跨书稳定的规范化分组键。"""

    key: str
    name: str
    aliases: list[str] = Field(default_factory=list)
    source: Literal["opf_creator", "user_edited", "fallback"] = "opf_creator"


class BookScope(BaseModel):
    """检索范围（spec 6.2）。空 `document_ids` 表示整个书库。"""

    document_ids: list[str] = Field(default_factory=list)
    work_ids: list[str] = Field(default_factory=list)
    author_keys: list[str] = Field(default_factory=list)
    section_id: str | None = None
    source_roles: list[SourceRole] = Field(default_factory=lambda: [SourceRole.PRIMARY_TEXT])

    @model_validator(mode="after")
    def _check_section_scope(self) -> "BookScope":
        if self.section_id is not None and len(self.document_ids) != 1:
            raise ValueError("section_id requires exactly one document scope")
        return self


class ContextResolution(BaseModel):
    """`resolve_reading_context` 输出（spec 10.2、14.4.2）。"""

    ok: bool = True
    resolved_anchor: ReadingAnchor | None = None
    resolved_scope: BookScope
    candidates: list[AnchorCandidate] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class EvidenceItem(BaseModel):
    """EvidencePacket 的单条证据（spec 8.4）。"""

    span_id: str
    document_id: str
    author_key: str = ""
    work_title: str = ""
    section_path: list[str] = Field(default_factory=list)
    block_id: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    exact_text: str
    source_role: SourceRole


class EvidenceGroup(BaseModel):
    """按作者分组的证据（spec 8.4）。"""

    author_key: str
    author_name: str = ""
    work_ids: list[str] = Field(default_factory=list)
    items: list[EvidenceItem] = Field(default_factory=list)
    coverage: Literal["found", "not_in_library", "no_relevant_passage"] = "found"


class EvidencePacket(BaseModel):
    """证据集合（spec 8.4）：由服务端组装，不创建 Span。"""

    anchor: ReadingAnchor | None = None
    scope: BookScope
    groups: list[EvidenceGroup] = Field(default_factory=list)
    section_context: list[str] = Field(default_factory=list)
    retrieval_notes: list[str] = Field(default_factory=list)
    missing_authors: list[str] = Field(default_factory=list)
    truncated: bool = False


class RetrievalQuery(BaseModel):
    """检索输入（spec 8.2）：范围由 `BookScope` 定义，limit 硬上限在 API 层校验。"""

    query: str
    scope: BookScope = Field(default_factory=BookScope)
    limit: int = Field(default=8, ge=1)


class SourceLocator(BaseModel):
    spine_href: str | None = None
    dom_path: str | None = None
    printed_page: str | None = None
    canonical_reference: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class Claim(BaseModel):
    text: str
    claim_type: ClaimType
    frame: Literal["per_author", "comparison", "synthesis"] = "per_author"
    author_key: str | None = None
    evidence_span_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_author(self) -> "Claim":
        if self.frame == "per_author" and self.author_key is None:
            raise ValueError("per_author claim requires author_key")
        return self


class GeneralDiscussion(BaseModel):
    """用户显式选择一般性讨论时的输出；明确无原文依据，不产生 Citation。"""

    text: str
    disclaimer: str = "该段为一般性讨论，无当前书库原文依据。"


class StudyAnswer(BaseModel):
    status: AnswerStatus
    claims: list[Claim] = Field(default_factory=list)
    general_discussion: GeneralDiscussion | None = None
    discussion_mode: bool = False
    teaching_prompt: str | None = None
    unresolved_issues: list[str] = Field(default_factory=list)


class Citation(BaseModel):
    citation_id: str
    span_id: str
    exact_text: str
    work_title: str
    edition_label: str
    section_path: list[str]
    block_id: str
    source_role: SourceRole
    printed_page: str | None = None
    canonical_reference: str | None = None


class ConceptCard(BaseModel):
    work_id: str
    concept_name: str
    aliases: list[str] = Field(default_factory=list)
    original_terms: list[str] = Field(default_factory=list)
    definition_span_ids: list[str] = Field(default_factory=list)
    ai_summary: str | None = None
    learner_paraphrase: str | None = None
    open_questions: list[str] = Field(default_factory=list)
    verification_status: Literal["draft", "verified"] = "draft"


class ImportQualityReport(BaseModel):
    section_count: int = 0
    block_count: int = 0
    empty_sections: list[str] = Field(default_factory=list)
    duplicate_blocks: list[str] = Field(default_factory=list)
    unmatched_toc_items: list[str] = Field(default_factory=list)
    orphan_notes: list[str] = Field(default_factory=list)
    unhandled_html_tags: dict[str, int] = Field(default_factory=dict)
    image_count: int = 0
    table_count: int = 0
    author_resolution: Literal["ok", "missing", "fallback"] = "ok"
    note_role_resolution: Literal["ok", "unknown"] = "ok"
    index_status: str = "pending"
    warnings: list[str] = Field(default_factory=list)


class ErrorEnvelope(BaseModel):
    code: str
    message: str
    request_id: str
    details: dict[str, Any] = Field(default_factory=dict)


class ToolError(BaseModel):
    code: str
    message: str
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    ok: bool
    data: dict | list | None = None
    error: ToolError | None = None


class AgentEventEnvelope(BaseModel):
    run_id: str
    sequence: int
    event_type: str
    created_at: datetime
    payload: dict[str, Any] = Field(default_factory=dict)
