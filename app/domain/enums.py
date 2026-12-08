"""领域枚举与数据契约（DEVELOPMENT_SPEC 第 6.2 节的唯一实现来源）。

Pydantic 与 SQLAlchemy 都从这里取枚举；不在 ORM 层重复定义术语。
"""

from enum import StrEnum
from typing import Literal


class SourceRole(StrEnum):
    PRIMARY_TEXT = "primary_text"
    TRANSLATOR_NOTE = "translator_note"
    SECONDARY_INTERPRETATION = "secondary_interpretation"
    AI_INTERPRETATION = "ai_interpretation"
    LEARNER_NOTE = "learner_note"


class BlockType(StrEnum):
    PARAGRAPH = "paragraph"
    HEADING = "heading"
    FOOTNOTE = "footnote"
    ENDNOTE = "endnote"
    QUOTE = "quote"
    TABLE = "table"
    OTHER = "other"


class DocumentStatus(StrEnum):
    UPLOADED = "uploaded"
    DETECTING = "detecting"
    CONVERTING = "converting"
    PARSING = "parsing"
    AWAITING_METADATA = "awaiting_metadata"
    INDEXING = "indexing"
    READY = "ready"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ImportStage(StrEnum):
    UPLOADED = "uploaded"
    DETECTING = "detecting"
    CONVERTING = "converting"
    PARSING = "parsing"
    AWAITING_METADATA = "awaiting_metadata"
    INDEXING = "indexing"
    READY = "ready"
    FAILED = "failed"
    CANCELLED = "cancelled"


class MemoryType(StrEnum):
    READING_POSITION = "reading_position"
    CONCEPT_CARD = "concept_card"
    LEARNER_NOTE = "learner_note"
    MISCONCEPTION = "misconception"
    OPEN_QUESTION = "open_question"
    TEACHING_PREFERENCE = "teaching_preference"


class MemoryStatus(StrEnum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    REVOKED = "revoked"


class ProposalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


class StudyMode(StrEnum):
    LOCATE = "locate"
    CLOSE_READ = "close_read"
    SOCRATIC = "socratic"


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AnswerStatus(StrEnum):
    ANSWERED = "answered"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    NEEDS_USER_INPUT = "needs_user_input"


ClaimType = Literal[
    "textual_fact", "commentator_view", "ai_interpretation", "open_question"
]
