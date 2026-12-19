"""记忆领域模型与 payload 校验（DEVELOPMENT_SPEC 13.2、14.7，v1.14）。

各 `memory_type` 的 payload 形状在此冻结；写入提案、批准、用户创建、修订都必须经过
`validate_memory_payload`，未知字段拒绝（extra=forbid）。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.domain.enums import MemoryType
from app.services.errors import ServiceError

# 记忆状态（spec 13.2）
MEMORY_ACTIVE = "active"
MEMORY_SUPERSEDED = "superseded"
MEMORY_REVOKED = "revoked"

PROPOSAL_PENDING = "pending"
PROPOSAL_APPROVED = "approved"
PROPOSAL_REJECTED = "rejected"
PROPOSAL_CANCELLED = "cancelled"

# 提案/用户创建允许的 memory_type（reading_position 不进记忆召回，spec 13.1）。
WRITABLE_MEMORY_TYPES: frozenset[str] = frozenset(
    {
        MemoryType.CONCEPT_CARD.value,
        MemoryType.LEARNER_NOTE.value,
        MemoryType.MISCONCEPTION.value,
        MemoryType.OPEN_QUESTION.value,
        MemoryType.TEACHING_PREFERENCE.value,
    }
)

# 工具/提案路径允许的类型（teaching_preference 由用户设置，不走提案，D99）。
PROPOSAL_MEMORY_TYPES: frozenset[str] = frozenset(
    {
        MemoryType.CONCEPT_CARD.value,
        MemoryType.LEARNER_NOTE.value,
        MemoryType.MISCONCEPTION.value,
        MemoryType.OPEN_QUESTION.value,
    }
)


class ConceptCardPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    concept_id: str | None = None
    work_id: str = ""
    concept_name: str = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)
    original_terms: list[str] = Field(default_factory=list)
    definition_span_ids: list[str] = Field(default_factory=list)
    ai_summary: str | None = None
    learner_paraphrase: str | None = None
    open_questions: list[str] = Field(default_factory=list)
    verification_status: Literal["draft", "verified"] = "draft"


class MisconceptionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1)
    correction: str | None = None
    resolved: bool = False


class OpenQuestionPayload(BaseModel):
    """`open_question`：规范字段 `question`／`context`；兼容 M12 的 `query`／`summary`。"""

    model_config = ConfigDict(extra="forbid")

    question: str | None = None
    context: str | None = None
    query: str | None = None
    summary: str | None = None

    @model_validator(mode="after")
    def _check_question(self) -> OpenQuestionPayload:
        values = [self.question, self.query, self.summary]
        if not any(isinstance(value, str) and value.strip() for value in values):
            raise ValueError("open_question 需要 question（或兼容字段 query/summary）")
        return self


class LearnerNotePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)


class TeachingPreferencePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preference: str = Field(min_length=1)
    value: str = ""


PAYLOAD_MODELS: dict[str, type[BaseModel]] = {
    MemoryType.CONCEPT_CARD.value: ConceptCardPayload,
    MemoryType.MISCONCEPTION.value: MisconceptionPayload,
    MemoryType.OPEN_QUESTION.value: OpenQuestionPayload,
    MemoryType.LEARNER_NOTE.value: LearnerNotePayload,
    MemoryType.TEACHING_PREFERENCE.value: TeachingPreferencePayload,
}


def validate_memory_payload(memory_type: str, payload: Any) -> dict[str, Any]:
    """校验并规范化 payload；失败抛 422 `INVALID_ARGUMENTS`（reason=invalid_payload）。"""
    if memory_type not in PAYLOAD_MODELS:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"未知 memory_type：{memory_type}",
            422,
            {"reason": "invalid_memory_type", "memory_type": memory_type},
        )
    if not isinstance(payload, dict):
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "payload 必须是对象。",
            422,
            {"reason": "invalid_payload"},
        )
    try:
        model = PAYLOAD_MODELS[memory_type].model_validate(payload)
    except ValidationError as exc:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "记忆 payload 不合法。",
            422,
            {
                "reason": "invalid_payload",
                "errors": [
                    {"loc": list(err.get("loc", ())), "msg": err.get("msg"), "type": err.get("type")}
                    for err in exc.errors()[:8]
                ],
            },
        ) from exc
    return model.model_dump(mode="json")
