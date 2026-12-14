"""M3 仓储层单元测试：确定性 ID、事务回滚与 section_path 推导。"""

import pytest
from sqlalchemy import text as sa_text

from app.domain.enums import BlockType, SourceRole
from app.domain.models import AuthorRef
from app.importers.base import (
    ParsedBlock,
    ParsedBook,
    ParsedLink,
    ParsedSection,
    TocNode,
    author_key_for,
)
from app.importers.quality import ImportQualityReport
from app.repository import books
from app.repository.models import (
    Block,
    BlockLink,
    Document,
    Edition,
    ExactIndexMeta,
    Section,
    Work,
)


def _parsed(document_id: str = "doc_unit", title: str = "测试书") -> ParsedBook:
    return ParsedBook(
        document_id=document_id,
        file_hash="d" * 64,
        parser_version="test/1",
        title=title,
        author=AuthorRef(key="tester", name="Tester"),
        author_key="tester",
        toc=[TocNode(title="第一章", href="chap1.xhtml", order=0)],
        toc_source="nav",
        sections=[
            ParsedSection(
                id="sec_1", title="第一章", reading_order=0, source_href="chap1.xhtml"
            )
        ],
        blocks=[
            ParsedBlock(
                id="blk_1", section_id="sec_1", reading_order=0,
                block_type=BlockType.PARAGRAPH, source_role=SourceRole.PRIMARY_TEXT,
                text="测试正文", text_hash="sha256:" + "a" * 64, source_locator={},
            )
        ],
        links=[
            ParsedLink(
                source_block_id="blk_1", source_spine_href="chap1.xhtml",
                link_type="reference", target_block_id=None, external_href="https://x",
            )
        ],
        stats={"block_count": 1},
        quality=ImportQualityReport(section_count=1, block_count=1),
    )


def test_identifiers_are_deterministic():
    assert books.author_id_for("plato") == books.author_id_for("plato")
    assert books.work_id_for("plato", "Republic") == books.work_id_for(
        "plato", "  republic  "
    )
    assert books.work_id_for("plato", "Republic") != books.work_id_for("plato", "Laws")
    assert books.edition_id_for("work_x", "h1") != books.edition_id_for("work_x", "h2")
    assert books.position_id_for("doc_x") == books.position_id_for("doc_x")


def test_persist_is_transactional_and_skips_external_links(session):  # noqa: ANN001
    document = books.persist_parsed_book(session, _parsed(), source_path="originals/x.epub")
    session.commit()
    assert document.status == "ready"
    assert document.edition_id
    assert session.query(BlockLink).count() == 0  # 外部链接不落库
    assert session.query(Document).count() == 1

    # 同一 ParsedBook 再次落库：沿用同一 Document_id 并重建子行，不翻倍
    books.persist_parsed_book(session, _parsed(), source_path="originals/x.epub")
    session.commit()
    assert session.query(Block).count() == 1
    assert session.query(Section).count() == 1

    # M6：重导入后 FTS 行与 meta 不重复、不残留旧行
    fts_rows = session.execute(
        sa_text("SELECT COUNT(*) FROM search_exact_index WHERE document_id='doc_unit'")
    ).scalar()
    assert fts_rows == 1
    meta = session.query(ExactIndexMeta).filter(ExactIndexMeta.document_id == "doc_unit").one()
    assert meta.status == "ready" and meta.row_count == 1
    assert session.query(Document).one().quality_report["exact_index_status"] == "ready"


def test_persist_rolls_back_on_child_failure(session, monkeypatch):  # noqa: ANN001
    original = books.BlockLink

    class ExplodingLink(original):  # noqa: N801
        def __init__(self, *args, **kwargs):  # noqa: ANN001
            raise RuntimeError("boom")

    parsed = _parsed()
    parsed.links.append(
        ParsedLink(
            source_block_id="blk_1", source_spine_href="chap1.xhtml",
            link_type="reference", target_block_id="blk_1",
        )
    )
    monkeypatch.setattr(books, "BlockLink", ExplodingLink)
    with pytest.raises(RuntimeError):
        books.persist_parsed_book(session, parsed, source_path="originals/x.epub")
    session.rollback()
    # flush 阶段已写入的部分必须随事务回滚
    assert session.query(Document).filter(Document.id == "doc_unit").count() == 0
    assert session.query(Block).count() == 0


def test_section_path_from_toc_and_flat_fallback(session):  # noqa: ANN001
    parsed = _parsed()
    parsed.toc = [
        TocNode(
            title="第一部",
            order=0,
            children=[TocNode(title="第一章", href="chap1.xhtml", order=1)],
        )
    ]
    document = books.persist_parsed_book(session, parsed, source_path="originals/x.epub")
    session.commit()
    section = session.get(Section, "sec_1")
    path, source = books.resolve_section_path(document, section)
    assert path == ["第一部", "第一章"]
    assert source == "toc"

    # 找不到 TOC 节点（href 不匹配）→ flat
    document.toc_json = {"source": "nav", "nodes": []}
    session.flush()
    path, source = books.resolve_section_path(document, section)
    assert path == ["第一章"]
    assert source == "flat"


def test_document_metadata_patch_keeps_work_id(session):  # noqa: ANN001
    document = books.persist_parsed_book(session, _parsed(), source_path="originals/x.epub")
    session.commit()
    edition = session.get(Edition, document.edition_id)
    work_id = edition.work_id
    work = session.get(Work, work_id)

    books.update_document_metadata(session, document, author_name="新 作者", title="新标题")
    session.commit()
    assert work.id == work_id
    assert work.title == "新标题"
    assert work.author == "新 作者"
    assert work.author_key == author_key_for("新 作者")
    assert work.author_id == books.author_id_for(author_key_for("新 作者"))
