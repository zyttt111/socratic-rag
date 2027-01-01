"""Fixture EPUB 的结构契约：后续 M1/M2 会假定这些特征。

不依赖网络；直接读取提交的二进制。
"""

import zipfile
from pathlib import Path

import pytest
from ebooklib import epub
from lxml import etree

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"
CHINESE = FIXTURES / "zhuangzi_inner_chapters_excerpt.epub"
KANT = FIXTURES / "kant_prolegomena_excerpt.epub"


def _entries(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as z:
        return z.namelist()


def _opf(path: Path) -> etree._Element:
    with zipfile.ZipFile(path) as z:
        return etree.fromstring(z.read("EPUB/content.opf"))


def _spine_ids(tree: etree._Element) -> list[str]:
    ns = {"opf": "http://www.idpf.org/2007/opf"}
    return [el.get("idref") for el in tree.xpath("//opf:itemref", namespaces=ns)]


def test_fixtures_exist_and_are_valid_zip():
    for path in (ENGLISH, CHINESE):
        assert path.exists(), f"缺少 Fixture: {path.name}"
        entries = _entries(path)
        assert entries[0] == "mimetype"
        assert entries[1] == "META-INF/container.xml"
        assert "EPUB/content.opf" in entries
        # mimetype 必须未压缩
        with zipfile.ZipFile(path) as z:
            info = z.getinfo("mimetype")
            assert info.compress_type == zipfile.ZIP_STORED


def test_english_fixture_has_nested_toc_in_ncx_order_different_from_spine():
    book = epub.read_epub(ENGLISH)
    assert book.get_metadata("DC", "language")[0][0] == "en"

    tree = _opf(ENGLISH)
    spine = _spine_ids(tree)
    assert spine == ["nav", "book1", "book7_cave", "book7_good", "notes"]

    # NCX 存在且被 spine 引用；目录顺序故意与 spine 不同
    entries = _entries(ENGLISH)
    assert "EPUB/toc.ncx" in entries
    with zipfile.ZipFile(ENGLISH) as z:
        ncx = etree.fromstring(z.read("EPUB/toc.ncx"))
    ns = {"ncx": "http://www.daisy.org/z3986/2005/ncx/"}
    nav_srcs = [
        content.get("src")
        for content in ncx.xpath("//ncx:navPoint/ncx:content", namespaces=ns)
    ]
    assert nav_srcs[0] in ("text/book7_good.xhtml", "text/book7_cave.xhtml")
    assert nav_srcs[-1] == "text/notes.xhtml"
    assert nav_srcs != ["text/book1.xhtml", "text/book7_cave.xhtml",
                        "text/book7_good.xhtml", "text/notes.xhtml"]

    # 多级目录：Book VII 下有两个子节点
    top_points = ncx.xpath("//ncx:navMap/ncx:navPoint", namespaces=ns)
    book7 = [p for p in top_points if p.xpath("./ncx:navLabel/ncx:text/text()",
                                             namespaces=ns) == ["Book VII"]]
    assert book7, "缺少 Book VII 目录节点"
    assert len(book7[0].xpath("./ncx:navPoint", namespaces=ns)) == 2


def test_english_fixture_chapters_contain_footnote_refs_and_notes_targets():
    book = epub.read_epub(ENGLISH)
    by_name = {item.get_name(): item for item in book.get_items() if isinstance(item, epub.EpubHtml)}
    assert "text/book7_cave.xhtml" in by_name
    assert "text/notes.xhtml" in by_name

    cave = by_name["text/book7_cave.xhtml"].get_content().decode("utf-8")
    assert 'href="notes.xhtml#fn2"' in cave
    assert "shadows of the images" in cave

    notes = by_name["text/notes.xhtml"].get_content().decode("utf-8")
    assert 'id="fn1"' in notes
    assert 'id="fn2"' in notes
    assert "book7_cave.xhtml#fnref2" in notes


def test_chinese_fixture_has_no_ncx_but_has_nav():
    entries = _entries(CHINESE)
    assert "EPUB/toc.ncx" not in entries
    assert "EPUB/nav.xhtml" in entries

    tree = _opf(CHINESE)
    ns = {"opf": "http://www.idpf.org/2007/opf"}
    media_types = [
        item.get("media-type") for item in tree.xpath("//opf:item", namespaces=ns)
    ]
    assert "application/x-dtbncx+xml" not in media_types
    assert any(
        item.get("properties") == "nav" for item in tree.xpath("//opf:item", namespaces=ns)
    )

    with zipfile.ZipFile(CHINESE) as z:
        nav = z.read("EPUB/nav.xhtml").decode("utf-8")
    assert 'epub:type="toc"' in nav
    assert "text/qiwu.xhtml" in nav


def test_chinese_fixture_contains_empty_section_and_cjk_paragraphs():
    book = epub.read_epub(CHINESE)
    by_name = {item.get_name(): item for item in book.get_items() if isinstance(item, epub.EpubHtml)}
    empty = by_name["text/yangsheng.xhtml"].get_content().decode("utf-8")
    assert "北冥有鱼" not in empty
    assert "<p>" not in empty

    xiaoyao = by_name["text/xiaoyao.xhtml"].get_content().decode("utf-8")
    assert "北冥有鱼，其名为鲲" in xiaoyao
    assert "鲲之大，不知其几千里也" in xiaoyao


def test_fixture_generation_is_deterministic():
    """重新生成到临时目录应与已提交文件字节一致（固定 mtime）。"""
    import subprocess
    import sys

    from app.config import PROJECT_ROOT

    script = PROJECT_ROOT / "tests" / "fixtures" / "build_fixtures.py"
    before = {p.name: p.read_bytes() for p in (ENGLISH, CHINESE)}
    result = subprocess.run(
        [sys.executable, str(script)], cwd=PROJECT_ROOT, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    after = {p.name: p.read_bytes() for p in (ENGLISH, CHINESE)}
    assert before == after, "Fixture 生成不确定：请检查 mtime 与 zip 写入顺序"


@pytest.mark.parametrize("path", [ENGLISH, CHINESE])
def test_fixture_has_no_absolute_or_traversal_paths(path: Path):
    for name in _entries(path):
        assert not name.startswith("/")
        assert ".." not in Path(name).parts


# ---------------------------------------------------------------------------
# N1.5 第三本 Fixture：康德《任何一种能够作为科学出现的未来形而上学导论》
# 原样提交（不重打包、不经 build_fixtures.py 生成），只锁结构与可解析性。
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not KANT.exists(), reason="康德 EPUB 受版权保护、不入库；本地自备 tests/fixtures/kant_prolegomena_excerpt.epub 后运行")
def test_kant_fixture_is_valid_epub_with_expected_structure():
    assert KANT.exists()
    entries = _entries(KANT)
    assert entries[0] == "mimetype"
    assert "META-INF/container.xml" in entries
    with zipfile.ZipFile(KANT) as z:
        tree = etree.fromstring(z.read("content.opf"))
    ns = {"dc": "http://purl.org/dc/elements/1.1/"}
    titles = tree.xpath("//dc:title/text()", namespaces=ns)
    creators = tree.xpath("//dc:creator/text()", namespaces=ns)
    assert titles == ["任何一种能够作为科学出现的未来形而上学导论"]
    assert creators == ["【德】康德"]


@pytest.mark.skipif(not KANT.exists(), reason="康德 EPUB 受版权保护、不入库；本地自备 tests/fixtures/kant_prolegomena_excerpt.epub 后运行")
def test_kant_fixture_parses_to_blocks_sections_and_author_key():
    from app.config import Settings
    from app.importers.epub_importer import EpubImporter

    parsed = EpubImporter(Settings(app_data_dir=FIXTURES)).parse(KANT)
    assert parsed.author_key == "德康德"
    assert parsed.language == "zh"
    assert len(parsed.sections) == 12
    assert len(parsed.blocks) == 1391
    section_titles = [section.title for section in parsed.sections]
    for expected in ("导言", "前言 论一切形而上学知识的特点", "《导论》的总问题", "先验的主要问题"):
        assert expected in section_titles
    texts = "".join(block.text for block in parsed.blocks)
    for phrase in ("先天综合命题", "自在之物", "因果连结概念", "纯粹理性"):
        assert phrase in texts
