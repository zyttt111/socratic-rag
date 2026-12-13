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
    DELETING = "deleting"


class ImportStage(StrEnum):
    UPLOADED = "uploaded"
    DETECTING = "detecting"
    CONVERTING = "converting"
    PARSING = "parsing"
    AWAITING_METADATA = "awaiting_metadata"
    INDEXING = "indexing"
    READY = "ready"
    FAILED = "failed"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"


# 导入 Job 未到终态；服务重启时统一置 IMPORT_INTERRUPTED。
ACTIVE_IMPORT_STATUSES: frozenset[str] = frozenset({
    ImportStage.UPLOADED.value,
    ImportStage.DETECTING.value,
    ImportStage.CONVERTING.value,
    ImportStage.PARSING.value,
    ImportStage.AWAITING_METADATA.value,
    ImportStage.INDEXING.value,
    ImportStage.CANCELLING.value,
})


class NoteType(StrEnum):
    EXCERPT = "excerpt"
    ANNOTATION = "annotation"
    QUESTION = "question"
    AI_SUMMARY = "ai_summary"


class NoteOrigin(StrEnum):
    USER = "user"
    AI = "ai"


class NoteStatus(StrEnum):
    ACTIVE = "active"
    SOURCE_STALE = "source_stale"
    ARCHIVED = "archived"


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
    COMPARE = "compare"


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ImportErrorCode(StrEnum):
    """导入阶段错误码（DEVELOPMENT_SPEC 第 9.4 节）。

    前端按 code 给出可操作提示；错误详情不包含堆栈。
    """

    INVALID_EPUB = "INVALID_EPUB"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    EMPTY_DOCUMENT = "EMPTY_DOCUMENT"
    ZIP_PATH_TRAVERSAL = "ZIP_PATH_TRAVERSAL"
    ZIP_LIMIT_EXCEEDED = "ZIP_LIMIT_EXCEEDED"
    DUPLICATE_DOCUMENT = "DUPLICATE_DOCUMENT"
    CONVERTER_UNAVAILABLE = "CONVERTER_UNAVAILABLE"
    CONVERSION_FAILED = "CONVERSION_FAILED"
    DRM_PROTECTED = "DRM_PROTECTED"
    UPLOAD_TOO_LARGE = "UPLOAD_TOO_LARGE"
    IMPORT_INTERRUPTED = "IMPORT_INTERRUPTED"


class AnswerStatus(StrEnum):
    ANSWERED = "answered"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    NEEDS_USER_INPUT = "needs_user_input"


ClaimType = Literal[
    "textual_fact", "commentator_view", "ai_interpretation", "open_question"
]
