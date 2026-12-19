"""SQLAlchemy 表结构（DEVELOPMENT_SPEC 第 6.3 节，另加 import_jobs 见第 7.1 节）。

约定：
- 主键为字符串 ID（由应用层生成，前缀区分类型）。
- 枚举以字符串存储，校验在领域层完成，便于 SQLite 与未来迁移。
- 外键级联删除仅作用于派生数据；源文件由导入服务负责删除策略。
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(server_default=func.current_timestamp())
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.current_timestamp(), onupdate=func.current_timestamp()
    )


class Author(TimestampMixin, Base):
    """作者规范实体（spec 6.3）。`id = "aut_" + short_digest(author_key)`。"""

    __tablename__ = "authors"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    canonical_name: Mapped[str] = mapped_column(String(256), nullable=False)
    aliases_json: Mapped[list | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")


class Work(TimestampMixin, Base):
    __tablename__ = "works"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    author: Mapped[str] = mapped_column(String(256), nullable=False)
    author_id: Mapped[str | None] = mapped_column(
        ForeignKey("authors.id", ondelete="SET NULL"), index=True
    )
    author_key: Mapped[str | None] = mapped_column(String(256), index=True)
    language: Mapped[str | None] = mapped_column(String(16))

    editions: Mapped[list["Edition"]] = relationship(back_populates="work")


class Edition(TimestampMixin, Base):
    __tablename__ = "editions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    work_id: Mapped[str] = mapped_column(ForeignKey("works.id", ondelete="CASCADE"), index=True)
    translator: Mapped[str | None] = mapped_column(String(256))
    publisher: Mapped[str | None] = mapped_column(String(256))
    pub_date: Mapped[str | None] = mapped_column(String(64))
    isbn: Mapped[str | None] = mapped_column(String(32))
    language: Mapped[str | None] = mapped_column(String(16))
    citation_scheme: Mapped[str | None] = mapped_column(String(128))

    work: Mapped[Work] = relationship(back_populates="editions")
    documents: Mapped[list["Document"]] = relationship(back_populates="edition")


class Document(TimestampMixin, Base):
    __tablename__ = "documents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    edition_id: Mapped[str | None] = mapped_column(
        ForeignKey("editions.id", ondelete="CASCADE"), index=True
    )
    file_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    file_format: Mapped[str] = mapped_column(String(16), nullable=False)
    source_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    parser_version: Mapped[str | None] = mapped_column(String(64))
    conversion_chain: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="uploaded")
    quality_report: Mapped[dict | None] = mapped_column(JSON)
    toc_json: Mapped[dict | None] = mapped_column(JSON)

    edition: Mapped[Edition] = relationship(back_populates="documents")
    sections: Mapped[list["Section"]] = relationship(
        back_populates="document", cascade="all, delete-orphan"
    )
    blocks: Mapped[list["Block"]] = relationship(
        back_populates="document", cascade="all, delete-orphan"
    )


class ImportJob(TimestampMixin, Base):
    __tablename__ = "import_jobs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str | None] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="uploaded")
    stage: Mapped[str] = mapped_column(String(32), nullable=False, default="uploaded")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_detail: Mapped[str | None] = mapped_column(Text)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    duplicate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class Section(TimestampMixin, Base):
    __tablename__ = "sections"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    parent_id: Mapped[str | None] = mapped_column(
        ForeignKey("sections.id", ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    reading_order: Mapped[int] = mapped_column(Integer, nullable=False)
    source_href: Mapped[str | None] = mapped_column(String(1024))

    document: Mapped[Document] = relationship(back_populates="sections")
    blocks: Mapped[list["Block"]] = relationship(
        back_populates="section", cascade="all, delete-orphan"
    )

    __table_args__ = (UniqueConstraint("document_id", "reading_order"),)


class Block(TimestampMixin, Base):
    __tablename__ = "blocks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    section_id: Mapped[str] = mapped_column(
        ForeignKey("sections.id", ondelete="CASCADE"), index=True
    )
    # 冗余存 document_id，避免目录查询逐级 join，也便于按书过滤
    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    text_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    reading_order: Mapped[int] = mapped_column(Integer, nullable=False)
    block_type: Mapped[str] = mapped_column(String(16), nullable=False, default="paragraph")
    source_role: Mapped[str] = mapped_column(
        String(32), nullable=False, default="primary_text", server_default="primary_text"
    )
    source_locator: Mapped[dict | None] = mapped_column(JSON)

    section: Mapped[Section] = relationship(back_populates="blocks")
    document: Mapped[Document] = relationship(back_populates="blocks")
    spans: Mapped[list["Span"]] = relationship(
        back_populates="block", cascade="all, delete-orphan"
    )

    __table_args__ = (
        UniqueConstraint("document_id", "reading_order"),
        Index("ix_blocks_document_order", "document_id", "reading_order"),
    )


class BlockLink(TimestampMixin, Base):
    __tablename__ = "block_links"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_block_id: Mapped[str] = mapped_column(
        ForeignKey("blocks.id", ondelete="CASCADE"), index=True
    )
    target_block_id: Mapped[str] = mapped_column(
        ForeignKey("blocks.id", ondelete="CASCADE"), index=True
    )
    link_type: Mapped[str] = mapped_column(String(32), nullable=False, default="reference")

    __table_args__ = (
        Index("uq_block_links_edge", "source_block_id", "target_block_id", "link_type", unique=True),
    )


class Span(TimestampMixin, Base):
    """证据坐标（spec 6.3、8.2.2）。

    身份键 `(block_id, start, end, source_role)` 由唯一索引保证，重复物化返回同一行；
    `quote_hash` 由服务层按 Block 原文现算，不是调用方输入。
    """

    __tablename__ = "spans"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    block_id: Mapped[str] = mapped_column(
        ForeignKey("blocks.id", ondelete="CASCADE"), index=True
    )
    start: Mapped[int] = mapped_column(Integer, nullable=False)
    end: Mapped[int] = mapped_column(Integer, nullable=False)
    quote_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    source_role: Mapped[str] = mapped_column(String(32), nullable=False, default="primary_text")
    created_by_run_id: Mapped[str | None] = mapped_column(String(64))

    block: Mapped[Block] = relationship(back_populates="spans")

    __table_args__ = (
        Index("uq_spans_identity", "block_id", "start", "end", "source_role", unique=True),
    )


class Concept(TimestampMixin, Base):
    __tablename__ = "concepts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    work_id: Mapped[str] = mapped_column(ForeignKey("works.id", ondelete="CASCADE"), index=True)
    canonical_name: Mapped[str] = mapped_column(String(256), nullable=False)
    aliases: Mapped[list | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")

    __table_args__ = (UniqueConstraint("work_id", "canonical_name"),)


class ConceptMention(TimestampMixin, Base):
    __tablename__ = "concept_mentions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    concept_id: Mapped[str] = mapped_column(
        ForeignKey("concepts.id", ondelete="CASCADE"), index=True
    )
    span_id: Mapped[str] = mapped_column(ForeignKey("spans.id", ondelete="CASCADE"), index=True)
    mention_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="occurrence")
    verification_status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")


class StudySession(TimestampMixin, Base):
    __tablename__ = "study_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_anchor: Mapped[dict | None] = mapped_column(JSON)
    scope_json: Mapped[dict | None] = mapped_column(JSON)
    mode: Mapped[str] = mapped_column(String(32), nullable=False, default="close_read")

    runs: Mapped[list["StudyRun"]] = relationship(back_populates="session")


class StudyRun(TimestampMixin, Base):
    __tablename__ = "study_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("study_sessions.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    # 本次 Run 的 query/mode/anchor/scope/client_context；由 M11 创建时写入，禁止事后改写。
    request_json: Mapped[dict | None] = mapped_column(JSON)
    model_name: Mapped[str | None] = mapped_column(String(128))
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime | None] = mapped_column()
    ended_at: Mapped[datetime | None] = mapped_column()
    error_code: Mapped[str | None] = mapped_column(String(64))
    final_payload: Mapped[dict | None] = mapped_column(JSON)

    session: Mapped[StudySession] = relationship(back_populates="runs")
    events: Mapped[list["AgentEvent"]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class AgentEvent(Base):
    __tablename__ = "agent_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("study_runs.id", ondelete="CASCADE"), index=True
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(server_default=func.current_timestamp())

    run: Mapped[StudyRun] = relationship(back_populates="events")

    __table_args__ = (UniqueConstraint("run_id", "sequence"),)


class StudyMessage(Base):
    """会话消息（M11，迁移 0007）。

    只追加；会话刷新、重开书、重启后都从本表恢复，不以浏览器内存为唯一来源。
    `run_id` 可空（会话开场系统消息）；`citations_json` 只能引用本次 Run 的 Span。
    """

    __tablename__ = "study_messages"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("study_sessions.id", ondelete="CASCADE"), index=True
    )
    run_id: Mapped[str | None] = mapped_column(
        ForeignKey("study_runs.id", ondelete="SET NULL"), index=True
    )
    # 会话内单调递增序号（v1.8，D55）；消息恢复按它排序，不依赖秒级 created_at。
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    anchor_json: Mapped[dict | None] = mapped_column(JSON)
    citations_json: Mapped[list | None] = mapped_column(JSON)
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="system")
    created_at: Mapped[datetime] = mapped_column(server_default=func.current_timestamp())

    __table_args__ = (Index("ix_study_messages_session_order", "session_id", "ordinal"),)


class MemoryProposal(TimestampMixin, Base):
    __tablename__ = "memory_proposals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str | None] = mapped_column(
        ForeignKey("study_runs.id", ondelete="SET NULL"), index=True
    )
    memory_type: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    evidence: Mapped[list | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    # M15（迁移 0008）：显式作用域与审计链；scope_work_id 为空表示全局。
    scope_work_id: Mapped[str | None] = mapped_column(String(64), index=True)
    scope_document_id: Mapped[str | None] = mapped_column(String(64), index=True)
    source_note_id: Mapped[str | None] = mapped_column(String(64), index=True)
    decided_at: Mapped[datetime | None] = mapped_column()


class Memory(TimestampMixin, Base):
    __tablename__ = "memories"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    memory_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    evidence: Mapped[list | None] = mapped_column(JSON)
    supersedes_id: Mapped[str | None] = mapped_column(
        ForeignKey("memories.id", ondelete="SET NULL"), index=True
    )
    # M15（迁移 0008）：作用域与审计链（提案批准 / 笔记提升）。
    scope_work_id: Mapped[str | None] = mapped_column(String(64), index=True)
    scope_document_id: Mapped[str | None] = mapped_column(String(64), index=True)
    source_note_id: Mapped[str | None] = mapped_column(String(64), index=True)
    source_proposal_id: Mapped[str | None] = mapped_column(String(64), index=True)


class ReviewItem(TimestampMixin, Base):
    __tablename__ = "review_items"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    memory_id: Mapped[str] = mapped_column(
        ForeignKey("memories.id", ondelete="CASCADE"), index=True
    )
    due_at: Mapped[datetime | None] = mapped_column()
    state: Mapped[dict | None] = mapped_column(JSON)


class ReadingPosition(TimestampMixin, Base):
    """每本书一行，覆盖写（spec 7.8）。

    `block_id` / `section_id` 故意不建外键：Block 删除后仍要能区分「从未保存」与
    「位置失效」，后者返回 POSITION_STALE，不得静默回书首。
    """

    __tablename__ = "reading_positions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), unique=True, index=True
    )
    section_id: Mapped[str | None] = mapped_column(String(64))
    block_id: Mapped[str | None] = mapped_column(String(64))
    selection_start: Mapped[int | None] = mapped_column(Integer)
    selection_end: Mapped[int | None] = mapped_column(Integer)
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class DocumentTag(TimestampMixin, Base):
    """立场等标签（P1）；M3 只建表，不自动推断。"""

    __tablename__ = "document_tags"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    tag_type: Mapped[str] = mapped_column(String(32), nullable=False)
    label: Mapped[str] = mapped_column(String(256), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="user")

    __table_args__ = (UniqueConstraint("document_id", "tag_type", "label"),)


class Note(TimestampMixin, Base):
    """用户工作区笔记（EX1）。

    不挂在 documents 的级联外键上：删书时由应用层标记 source_stale，正文保留。
    """

    __tablename__ = "notes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(String(64), index=True)
    work_id: Mapped[str | None] = mapped_column(String(64), index=True)
    block_id: Mapped[str] = mapped_column(String(64), index=True)
    selection_start: Mapped[int | None] = mapped_column(Integer)
    selection_end: Mapped[int | None] = mapped_column(Integer)
    note_type: Mapped[str] = mapped_column(String(32), nullable=False)
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="user")
    body_md: Mapped[str] = mapped_column(Text, nullable=False)
    source_run_id: Mapped[str | None] = mapped_column(String(64))
    source_span_ids: Mapped[list | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class ExactIndexMeta(TimestampMixin, Base):
    """精确检索索引状态，每文档一行（spec 7.4.2）。

    FTS5 虚表 `search_exact_index` 不入 ORM（SQLAlchemy 无法映射虚表），
    由 `app.retrieval.exact_index` 通过原生 SQL 维护；本表只记录真实构建状态。
    """

    __tablename__ = "exact_index_meta"

    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokenizer: Mapped[str] = mapped_column(String(64), nullable=False, default="cjk-bigram+unicode61")
    index_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1")
    build_started_at: Mapped[datetime | None] = mapped_column()
    build_finished_at: Mapped[datetime | None] = mapped_column()
    error_code: Mapped[str | None] = mapped_column(String(64))


class BlockEmbedding(TimestampMixin, Base):
    """语义索引记录，一条 Block 一行（spec 8.2.1、A.7 D16）。

    `embedding` 以 float32 小端字节存储；`dim` 单列冗余，便于 manifest 校验时
    不反序列化向量。向量必须能解析回唯一 Block，不保存文本副本。
    """

    __tablename__ = "block_embeddings"

    block_id: Mapped[str] = mapped_column(
        ForeignKey("blocks.id", ondelete="CASCADE"), primary_key=True
    )
    document_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    section_id: Mapped[str | None] = mapped_column(String(64))
    author_key: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    source_role: Mapped[str] = mapped_column(String(32), nullable=False, default="primary_text")
    block_type: Mapped[str] = mapped_column(String(16), nullable=False, default="paragraph")
    reading_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    model: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    dim: Mapped[int] = mapped_column(Integer, nullable=False)
    index_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1")
    embedding: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class VectorIndexMeta(TimestampMixin, Base):
    """语义索引状态与 manifest，每文档一行（spec 8.2.1）。"""

    __tablename__ = "vector_index_meta"

    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    model: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    dim: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    index_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1")
    parser_version: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    build_started_at: Mapped[datetime | None] = mapped_column()
    build_finished_at: Mapped[datetime | None] = mapped_column()
    error_code: Mapped[str | None] = mapped_column(String(64))
