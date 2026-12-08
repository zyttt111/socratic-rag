"""领域模型：Pydantic 契约（DEVELOPMENT_SPEC 第 6.2、8.4、12.1、13.3 节）。

这些模型是 API、工具与 LLM 结构化输出的共同校验来源，不直接映射数据库。
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.domain.enums import AnswerStatus, ClaimType, SourceRole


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


class SourceLocator(BaseModel):
    spine_href: str | None = None
    dom_path: str | None = None
    printed_page: str | None = None
    canonical_reference: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class Claim(BaseModel):
    text: str
    claim_type: ClaimType
    evidence_span_ids: list[str] = Field(default_factory=list)


class StudyAnswer(BaseModel):
    status: AnswerStatus
    claims: list[Claim] = Field(default_factory=list)
    teaching_prompt: str | None = None
    unresolved_issues: list[str] = Field(default_factory=list)


class EvidenceItem(BaseModel):
    span_id: str
    document_id: str
    section_path: list[str]
    block_id: str
    start: int
    end: int
    exact_text: str
    source_role: SourceRole


class EvidencePacket(BaseModel):
    anchor: ReadingAnchor | None = None
    items: list[EvidenceItem] = Field(default_factory=list)
    section_context: list[str] = Field(default_factory=list)
    retrieval_notes: list[str] = Field(default_factory=list)
    truncated: bool = False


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
