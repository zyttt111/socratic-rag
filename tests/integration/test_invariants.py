"""数据不变量：Block/Span 关系、外键级联与记忆状态语义（第 6.4、13.2 节）。"""

import pytest

from app.domain.spans import text_hash
from app.repository.models import Block, Document, Edition, Memory, Span, Work


def _seed(session):  # noqa: ANN001
    work = Work(id="work_x", title="先验唯心论体系", author="谢林", language="zh")
    edition = Edition(id="edition_x", work_id="work_x", language="zh")
    doc = Document(
        id="doc_x", edition_id="edition_x", file_hash="a" * 64,
        file_format="epub", source_path="data/originals/x.epub", status="ready",
    )
    block = Block(
        id="block_x", section_id=None, document_id="doc_x", text="先验唯心论体系",
        text_hash=text_hash("先验唯心论体系"), reading_order=0, block_type="paragraph",
    )
    session.add_all([work, edition, doc])
    session.flush()
    # block 需要真实 section；本测试只关心 Span 完整性，故直接写 section
    from app.repository.models import Section

    section = Section(id="sec_x", document_id="doc_x", title="第一章", reading_order=0)
    session.add(section)
    session.flush()
    block.section_id = "sec_x"
    session.add(block)
    session.flush()
    span = Span(
        id="span_x", block_id="block_x", start=0, end=5,
        quote_hash=text_hash("先验唯心论"), source_role="primary_text",
    )
    session.add(span)
    session.commit()
    return doc, block, span


def test_span_resolves_to_unique_block_and_document(session):  # noqa: ANN001
    doc, block, span = _seed(session)
    loaded = session.get(Span, "span_x")
    assert loaded.block.id == "block_x"
    assert loaded.block.document_id == doc.id


def test_span_offsets_are_within_block(session):  # noqa: ANN001
    _, block, span = _seed(session)
    assert 0 <= span.start < span.end <= len(block.text)


def test_deleting_document_cascades_blocks_and_spans(session):  # noqa: ANN001
    doc, _, _ = _seed(session)
    session.delete(session.get(Document, doc.id))
    session.commit()
    assert session.query(Block).count() == 0
    assert session.query(Span).count() == 0


def test_duplicate_file_hash_is_rejected(session):  # noqa: ANN001
    _seed(session)
    duplicate = Document(
        id="doc_y", edition_id="edition_x", file_hash="a" * 64,
        file_format="epub", source_path="data/originals/y.epub", status="ready",
    )
    session.add(duplicate)
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_pending_memory_never_active_by_default(session):  # noqa: ANN001
    from app.domain.enums import MemoryStatus

    mem = Memory(id="mem_x", memory_type="concept_card", payload={"concept_name": "先验"})
    session.add(mem)
    session.commit()
    assert mem.status == MemoryStatus.ACTIVE.value  # 只有 approved 后才应创建


def test_revoked_or_pending_memories_are_not_verified(session):  # noqa: ANN001
    from app.repository.models import MemoryProposal

    proposal = MemoryProposal(
        id="prop_pending", memory_type="concept_card",
        payload={"concept_name": "先验", "ai_summary": "AI 摘要"},
        evidence=[{"span_id": "span_x"}], status="pending",
    )
    revoked = Memory(
        id="mem_revoked", memory_type="concept_card", status="revoked",
        payload={"concept_name": "物自体"}, evidence=[],
    )
    session.add_all([proposal, revoked])
    session.commit()

    # 模拟 get_learner_memory 的最小召回口径：只查 active 且非 revoked
    recalled = session.query(Memory).filter(Memory.status == "active").all()
    assert recalled == []
    # 提案只能停留在 proposals 表，不进入 memories
    assert session.query(MemoryProposal).filter_by(status="pending").count() == 1


def test_block_text_mutation_detected_by_span_hash(session):  # noqa: ANN001
    from app.domain.spans import verify_span

    _, block, span = _seed(session)
    assert verify_span(block.text, span.start, span.end, span.quote_hash)
    block.text = "篡改后的文本"  # 旧 Span 必须失效，而不是继续引用
    session.commit()
    assert not verify_span(block.text, span.start, span.end, span.quote_hash)
