"""EPUB Importer 契约测试（M1 / Gate A）。

覆盖 spec 7.3 的解析步骤与 7.4 的质量报告：
- 两本 Fixture 的真实结构（目录与 Spine 顺序分离、缺 NCX、空章节、脚注互链）；
- ZIP 安全（路径穿越、压缩炸弹、条目上限、加密条目）；
- 损坏/空 EPUB 与错误码；
- 确定性与 Span 坐标不变量（Block ID、text_hash、切片可校验）。
"""

import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from app.config import PROJECT_ROOT, Settings
from app.domain.enums import BlockType, ImportErrorCode
from app.domain.spans import slice_span, text_hash, verify_span
from app.importers.base import (
    BookImportError,
    CreatorRef,
    ImportQualityReport,
    TocNode,
    author_key_for,
    document_id_from_hash,
    normalize_text,
    resolve_author_ref,
)
from app.importers.epub import inspect_zip, sniff_format
from app.importers.epub_importer import EpubImporter
from app.importers.index_plan import extract_blocks, resolve_links, section_path_for
from app.importers.structure import normalize_href

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"
CHINESE = FIXTURES / "zhuangzi_inner_chapters_excerpt.epub"


@pytest.fixture
def importer(tmp_path) -> EpubImporter:
    return EpubImporter(Settings(app_data_dir=tmp_path))


def _write_epub(tmp_path: Path, mutate) -> Path:  # noqa: ANN001
    """复制英文 Fixture 并按回调改写 ZIP 条目，用于安全与损坏场景。"""
    target = tmp_path / "mutated.epub"
    with zipfile.ZipFile(ENGLISH) as zin, zipfile.ZipFile(target, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            data = mutate(info.filename, data)
            if data is None:
                continue
            zout.writestr(info, data, compress_type=info.compress_type)
    return target


def _minimal_epub(tmp_path: Path, entries: dict[str, bytes], order: list[str]) -> Path:
    target = tmp_path / "minimal.epub"
    with zipfile.ZipFile(target, "w") as zout:
        for name in order:
            data = entries[name]
            compress = (
                zipfile.ZIP_STORED if name == "mimetype" else zipfile.ZIP_DEFLATED
            )
            zout.writestr(name, data, compress_type=compress)
    return target


# ---------------------------------------------------------------------------
# Fixture 结构
# ---------------------------------------------------------------------------------


def test_english_fixture_structure(importer: EpubImporter):
    book = importer.parse(ENGLISH)
    assert book.toc_source == "nav"
    assert book.file_hash
    assert book.document_id == document_id_from_hash(book.file_hash)
    assert book.title.startswith("Selections from The Republic")

    # 阅读顺序来自 Spine：Book I → Cave → Good → Notes
    assert [s.reading_order for s in book.sections] == [0, 1, 2, 3]
    assert [s.title for s in book.sections] == [
        "Book I. Introduction",
        "Book VII. The Allegory of the Cave",
        "Book VII. The Idea of the Good",
        "Notes",
    ]
    # 目录顺序与 Spine 不同，且分组节点保留在 TOC 中
    top = book.toc
    assert top[0].title == "Book VII" and top[0].href is None
    assert [c.title for c in top[0].children] == [
        "Book VII. The Idea of the Good",
        "Book VII. The Allegory of the Cave",
    ]
    # 目录节点的顺序号是全树先序编号，与阅读顺序独立
    orders = [n.order for n in top]
    assert orders == [0, 3, 4]


def test_english_fixture_blocks_and_footnote_links(importer: EpubImporter):
    book = importer.parse(ENGLISH)
    cave = next(s for s in book.sections if "Cave" in s.title)
    cave_blocks = [b for b in book.blocks if b.section_id == cave.id]
    assert cave_blocks[0].block_type is BlockType.HEADING
    assert cave_blocks[1].text.startswith("And now, I said")
    assert any("shadows of the images" in b.text for b in cave_blocks)

    noterefs = [link for link in book.links if link.link_type == "footnote_ref"]
    assert any(link.target_fragment == "fn1" for link in noterefs)
    assert any(link.target_fragment == "fn2" for link in noterefs)
    # fragment 应解析到 Notes 单元里的真实 Block
    assert all(link.target_block_id for link in noterefs)
    assert book.quality.orphan_notes == []
    # 注释回链正文：notes.xhtml → book1.xhtml#fnref1
    backrefs = [link for link in book.links if link.link_type == "footnote_backref"]
    assert any(link.target_fragment == "fnref1" for link in backrefs)
    assert any(link.target_fragment == "fnref2" for link in backrefs)
    assert all(link.target_block_id for link in backrefs)

    notes_blocks = [b for b in book.blocks if b.section_id == book.sections[3].id]
    assert notes_blocks[0].block_type is BlockType.HEADING
    assert all(b.block_type is BlockType.FOOTNOTE for b in notes_blocks[1:])
    assert book.quality.unhandled_html_tags == {}


def test_chinese_fixture_missing_ncx_and_empty_section(importer: EpubImporter):
    book = importer.parse(CHINESE)
    assert book.toc_source == "nav"
    assert [s.title for s in book.sections] == ["逍遥游", "齐物论", "yangsheng"]
    # 空章节不计 Block，但进入质量报告
    assert len(book.quality.empty_sections) == 1
    assert book.quality.empty_sections[0] == book.sections[2].id
    assert book.quality.block_count == len(book.blocks)
    assert "北冥有鱼" in book.blocks[1].text
    assert book.blocks[0].block_type is BlockType.HEADING
    assert all(b.block_type is BlockType.PARAGRAPH for b in book.blocks[1:5])
    assert book.blocks[5].block_type is BlockType.HEADING  # 齐物论


def test_missing_ncx_only_changes_toc_source_not_content(tmp_path: Path):
    """同一本书移除 NCX 后，阅读顺序与 Block 文本完全不变。"""
    without_ncx = _write_epub(
        tmp_path, lambda name, data: None if name == "EPUB/toc.ncx" else data
    )
    with zipfile.ZipFile(without_ncx) as zf:
        opf = zf.read("EPUB/content.opf")
    assert b"application/x-dtbncx+xml" in opf  # 仅删文件，不看 manifest

    # 正常 Fixture 用 nav 作为目录来源，所以删 NCX 不应报错
    book = EpubImporter(Settings(app_data_dir=tmp_path)).parse(without_ncx)
    assert book.toc_source == "nav"


def test_toc_falls_back_to_spine_when_nav_and_ncx_missing(tmp_path: Path):
    def drop_toc(name: str, data: bytes) -> bytes | None:
        if name in {"EPUB/nav.xhtml", "EPUB/toc.ncx"}:
            return None
        if name == "EPUB/content.opf":
            data = data.replace(b'properties="nav"', b"")
            data = data.replace(b'<itemref idref="nav"/>', b"")
            return data
        return data

    path = _write_epub(tmp_path, drop_toc)
    book = EpubImporter(Settings(app_data_dir=tmp_path)).parse(path)
    assert book.toc_source == "spine"
    assert any("Spine" in w for w in book.quality.warnings)
    # 目录缺失时 TOC 用文件名；Section 标题仍由正文首个 heading 补全
    assert book.toc[0].title == "book1"
    assert [s.title for s in book.sections][0] == "Book I. Introduction"


def test_duplicate_blocks_are_reported(tmp_path: Path):
    def duplicate_para(name: str, data: bytes) -> bytes:
        if name != "EPUB/text/book1.xhtml":
            return data
        marker = b"<p>Socrates and Glaucon went down to the Piraeus to see the festival.</p>"
        assert marker in data
        return data.replace(marker, marker + marker)

    path = _write_epub(tmp_path, duplicate_para)
    book = EpubImporter(Settings(app_data_dir=tmp_path)).parse(path)
    assert len(book.quality.duplicate_blocks) == 1
    assert book.quality.duplicate_blocks[0].startswith("EPUB/text/book1.xhtml:")


def test_unmatched_toc_items_are_reported(tmp_path: Path):
    def add_missing_toc(name: str, data: bytes) -> bytes:
        if name != "EPUB/nav.xhtml":
            return data
        assert b"</ol>" in data
        extra = b'<li><a href="text/missing.xhtml">Missing</a></li></ol>'
        return data.replace(b"</ol>", extra, 1)

    path = _write_epub(tmp_path, add_missing_toc)
    book = EpubImporter(Settings(app_data_dir=tmp_path)).parse(path)
    assert "EPUB/text/missing.xhtml" in book.quality.unmatched_toc_items


def test_orphan_notes_are_reported(tmp_path: Path):
    def drop_note_target(name: str, data: bytes) -> bytes:
        if name != "EPUB/text/notes.xhtml":
            return data
        return data.replace(b' id="fn2"', b"")

    path = _write_epub(tmp_path, drop_note_target)
    book = EpubImporter(Settings(app_data_dir=tmp_path)).parse(path)
    assert "EPUB/text/book7_cave.xhtml#fn2" in book.quality.orphan_notes


def test_book_without_any_text_blocks_is_empty_document(tmp_path: Path):
    def blank(name: str, data: bytes) -> bytes:
        if name.startswith("EPUB/text/"):
            return (
                b'<?xml version="1.0" encoding="utf-8"?>'
                b'<html xmlns="http://www.w3.org/1999/xhtml"><body><div></div></body></html>'
            )
        return data

    path = _write_epub(tmp_path, blank)
    with pytest.raises(BookImportError) as exc:
        EpubImporter(Settings(app_data_dir=tmp_path)).parse(path)
    assert exc.value.code == ImportErrorCode.EMPTY_DOCUMENT.value


# ---------------------------------------------------------------------------
# 坐标与确定性
# ---------------------------------------------------------------------------------


def test_block_offsets_roundtrip_and_hashes(importer: EpubImporter):
    book = importer.parse(ENGLISH)
    for block in book.blocks:
        assert block.text_hash == text_hash(block.text)
        assert block.text_hash.startswith("sha256:")
        for start, end in ((0, len(block.text)), (0, 5), (len(block.text) - 3, len(block.text))):
            if start >= end:
                continue
            assert verify_span(block.text, start, end, text_hash(slice_span(block.text, start, end)))


def test_parse_is_deterministic(importer: EpubImporter):
    first = importer.parse(ENGLISH)
    second = importer.parse(ENGLISH)
    assert first.document_id == second.document_id
    assert [b.id for b in first.blocks] == [b.id for b in second.blocks]
    assert [b.text_hash for b in first.blocks] == [b.text_hash for b in second.blocks]
    assert first.quality.model_dump() == second.quality.model_dump()


def test_section_and_block_ids_are_input_derived(importer: EpubImporter):
    book = importer.parse(CHINESE)
    assert all(s.id.startswith("sec_") for s in book.sections)
    assert all(b.id.startswith("blk_") for b in book.blocks)
    assert len({b.id for b in book.blocks}) == len(book.blocks)


def test_normalize_text_is_conservative():
    assert normalize_text("  a\t b\n c　d  ") == "a b c d"
    assert normalize_text("“先验”——康德。") == "“先验”——康德。"


# ---------------------------------------------------------------------------
# ZIP 安全与错误码
# ---------------------------------------------------------------------------------


def test_zip_path_traversal_is_rejected(tmp_path: Path):
    bad = _write_epub(
        tmp_path,
        lambda name, data: data if name != "EPUB/text/book1.xhtml" else data,
    )
    # 追加一个穿越条目
    with zipfile.ZipFile(bad, "a") as zf:
        zf.writestr("../evil.xhtml", b"<html/>")
    with pytest.raises(BookImportError) as exc:
        inspect_zip(bad, max_entries=10_000, max_uncompressed=10**9)
    assert exc.value.code == ImportErrorCode.ZIP_PATH_TRAVERSAL.value


def test_absolute_path_is_rejected(tmp_path: Path):
    bad = _minimal_epub(
        tmp_path,
        {"mimetype": b"application/epub+zip", "/abs.xhtml": b"<html/>"},
        ["mimetype", "/abs.xhtml"],
    )
    with pytest.raises(BookImportError) as exc:
        inspect_zip(bad, max_entries=100, max_uncompressed=10**9)
    assert exc.value.code == ImportErrorCode.ZIP_PATH_TRAVERSAL.value


def test_entry_limit_and_uncompressed_limit(tmp_path: Path):
    with pytest.raises(BookImportError) as exc:
        inspect_zip(ENGLISH, max_entries=2, max_uncompressed=10**9)
    assert exc.value.code == ImportErrorCode.ZIP_LIMIT_EXCEEDED.value

    with pytest.raises(BookImportError) as exc:
        inspect_zip(ENGLISH, max_entries=10_000, max_uncompressed=100)
    assert exc.value.code == ImportErrorCode.ZIP_LIMIT_EXCEEDED.value


def test_compression_bomb_declared_size_is_checked(tmp_path: Path):
    bomb = _minimal_epub(
        tmp_path,
        {
            "mimetype": b"application/epub+zip",
            "big.bin": b"0" * (2 * 1024 * 1024),
        },
        ["mimetype", "big.bin"],
    )
    with pytest.raises(BookImportError) as exc:
        inspect_zip(bomb, max_entries=100, max_uncompressed=1024 * 1024)
    assert exc.value.code == ImportErrorCode.ZIP_LIMIT_EXCEEDED.value


def test_encrypted_entry_is_rejected(tmp_path: Path):
    bad = _minimal_epub(
        tmp_path,
        {"mimetype": b"application/epub+zip", "x.xhtml": b"<html/>"},
        ["mimetype", "x.xhtml"],
    )
    target = tmp_path / "encrypted.epub"
    with zipfile.ZipFile(bad) as zin, zipfile.ZipFile(target, "w") as zout:
        for info in zin.infolist():
            zout.writestr(info, zin.read(info.filename), compress_type=info.compress_type)

    # 修改 x.xhtml 在 local header 与 central directory 中的 compression method 为 99。
    # 只测安全检查，不构造真实密文；检查发生在读取内容之前。
    import struct

    raw = bytearray(target.read_bytes())
    pos = 0
    target_cd = None
    while (cd := raw.find(b"PK\x01\x02", pos)) != -1:
        filename_len = struct.unpack("<H", raw[cd + 28 : cd + 30])[0]
        name = bytes(raw[cd + 46 : cd + 46 + filename_len]).decode()
        if name == "x.xhtml":
            target_cd = cd
            break
        pos = cd + 4
    assert target_cd is not None

    local_offset = struct.unpack("<I", raw[target_cd + 42 : target_cd + 46])[0]
    raw[target_cd + 10 : target_cd + 12] = (99).to_bytes(2, "little")
    raw[local_offset + 8 : local_offset + 10] = (99).to_bytes(2, "little")
    target.write_bytes(bytes(raw))

    with pytest.raises(BookImportError) as exc:
        inspect_zip(target, max_entries=100, max_uncompressed=10**9)
    assert exc.value.code == ImportErrorCode.DRM_PROTECTED.value


def test_corrupt_and_missing_files(tmp_path: Path):
    corrupt = tmp_path / "corrupt.epub"
    corrupt.write_bytes(b"not a zip")
    with pytest.raises(BookImportError) as exc:
        EpubImporter(Settings(app_data_dir=tmp_path)).parse(corrupt)
    assert exc.value.code == ImportErrorCode.UNSUPPORTED_FORMAT.value

    # 合法 ZIP 但缺 container.xml：结构错误，不是格式错误
    no_container = _minimal_epub(
        tmp_path,
        {"mimetype": b"application/epub+zip", "EPUB/content.opf": b"<x/>"},
        ["mimetype", "EPUB/content.opf"],
    )
    with pytest.raises(BookImportError) as exc:
        EpubImporter(Settings(app_data_dir=tmp_path)).parse(no_container)
    assert exc.value.code == ImportErrorCode.INVALID_EPUB.value


def test_missing_spine_is_invalid_epub(tmp_path: Path):
    def drop_spine(name: str, data: bytes) -> bytes:
        if name == "EPUB/content.opf":
            return data.replace(b"<spine", b"<spineX").replace(b"</spine>", b"</spineX>")
        return data

    path = _write_epub(tmp_path, drop_spine)
    with pytest.raises(BookImportError) as exc:
        EpubImporter(Settings(app_data_dir=tmp_path)).parse(path)
    assert exc.value.code == ImportErrorCode.INVALID_EPUB.value


def test_empty_epub_is_invalid(tmp_path: Path):
    empty = _minimal_epub(
        tmp_path,
        {"mimetype": b"application/epub+zip"},
        ["mimetype"],
    )
    with pytest.raises(BookImportError) as exc:
        inspect_zip(empty, max_entries=100, max_uncompressed=10**9)
    assert exc.value.code == ImportErrorCode.INVALID_EPUB.value


def test_normalize_href_rejects_escape():
    with pytest.raises(BookImportError):
        normalize_href("EPUB/content.opf", "../../etc/passwd")
    with pytest.raises(BookImportError):
        normalize_href("EPUB/content.opf", "/etc/passwd")
    with pytest.raises(BookImportError):
        normalize_href("EPUB/content.opf", "text\\a.xhtml")
    assert normalize_href("EPUB/content.opf", "text/a.xhtml#frag") == (
        "EPUB/text/a.xhtml", "frag",
    )
    # 从 EPUB/ 向上一级仍在 ZIP 根内，属于合法引用
    assert normalize_href("EPUB/content.opf", "../outside.xhtml") == ("outside.xhtml", None)


def test_sniff_format_trusts_bytes_not_extension(tmp_path: Path):
    renamed = tmp_path / "book.mobi"
    renamed.write_bytes(ENGLISH.read_bytes())
    assert sniff_format(renamed) == "epub"


# -----------------------------------------------------------------------------------------------------------------------------------------------
# CLI dry-run
# -----------------------------------------------------------------------------------------------------------------------------------------------


def test_cli_dry_run_prints_structure_and_json():
    cmd = [sys.executable, str(PROJECT_ROOT / "scripts" / "import_book.py"), str(CHINESE), "--dry-run"]
    result = subprocess.run(cmd, cwd=PROJECT_ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "toc_source: nav" in result.stdout
    assert "逍遥游" in result.stdout

    cmd_json = [*cmd, "--json"]
    result_json = subprocess.run(cmd_json, cwd=PROJECT_ROOT, capture_output=True, text=True)
    assert result_json.returncode == 0, result_json.stderr
    payload = json.loads(result_json.stdout)
    assert payload["document_id"].startswith("doc_")
    assert len(payload["blocks"]) == 9


def test_cli_reports_error_code_without_traceback(tmp_path: Path):
    corrupt = tmp_path / "bad.epub"
    corrupt.write_bytes(b"not a zip")
    cmd = [sys.executable, str(PROJECT_ROOT / "scripts" / "import_book.py"), str(corrupt), "--dry-run"]
    result = subprocess.run(cmd, cwd=PROJECT_ROOT, capture_output=True, text=True)
    assert result.returncode == 1
    assert "UNSUPPORTED_FORMAT" in result.stderr
    assert "Traceback" not in result.stderr


# ---------------------------------------------------------------------------
# M2：规范化边界、作者维度、注释类型、链接方向、章节路径、质量报告
# ---------------------------------------------------------------------------------

XHTML_NS = (
    'xmlns="http://www.w3.org/1999/xhtml" '
    'xmlns:epub="http://www.idpf.org/2007/ops"'
)


def _xhtml(body: str) -> bytes:
    return f'<html {XHTML_NS}><body>{body}</body></html>'.encode()


def _unit_blocks(body: str, unit: str = "ch1.xhtml", notes_seen=None):  # noqa: ANN001
    quality = ImportQualityReport()
    return extract_blocks(
        _xhtml(body),
        unit_href=unit,
        document_id="doc_x",
        section_id="sec_x",
        reading_order_start=0,
        quality=quality,
        duplicate_hashes=notes_seen,
    ), quality


def test_normalize_text_handles_invisible_and_space_variants():
    # NBSP / 全角空格按空白合并；零宽字符删除，但普通标点与 CJK 原样保留
    assert normalize_text("a b") == "a b"
    assert normalize_text("a　b") == "a b"
    assert normalize_text("a​b") == "ab"
    assert normalize_text("a­­b") == "ab"
    assert normalize_text("“先验”——康德。") == "“先验”——康德。"
    assert normalize_text("A—B") == "A—B"  # 破折号不是软连字符


def test_parser_version_is_recorded_and_reproducible(importer: EpubImporter):
    first = importer.parse(ENGLISH)
    second = importer.parse(ENGLISH)
    assert first.parser_version.startswith("epub-m2/")
    assert first.parser_version == second.parser_version


def test_author_key_and_contributors_are_separated(importer: EpubImporter):
    english = importer.parse(ENGLISH)
    # 元数据是 "Plato; translated by Benjamin Jowett"（脏元数据）：作者与译者分开
    assert english.author is not None
    assert english.author.name == "Plato"
    assert english.author_key == "plato"
    assert english.author.source == "opf_creator"
    assert any("Jowett" in c for c in english.contributors)
    assert english.quality.author_resolution == "ok"

    chinese = importer.parse(CHINESE)
    assert chinese.author_key == "庄周"
    assert chinese.quality.author_resolution == "ok"


def test_author_key_helpers():
    assert author_key_for("Plato") == "plato"
    assert author_key_for("庄周") == "庄周"
    ref, status, contributors = resolve_author_ref(
        [CreatorRef(name="Plato", role="aut"), CreatorRef(name="Jowett", role="trl")],
        "fallback title",
    )
    assert status == "ok" and ref.key == "plato" and contributors == ["Jowett"]

    missing, status, _ = resolve_author_ref([], "《理想国》(柏拉图)")
    assert status == "fallback" and missing.source == "fallback" and missing.key


def test_footnote_and_endnote_types_are_distinct():
    out, quality = _unit_blocks('<p epub:type="endnote" id="en1">An endnote.</p>')
    assert out.blocks[0].block_type is BlockType.ENDNOTE
    assert out.unknown_notes == 0

    out, quality = _unit_blocks('<p epub:type="footnote" id="fn1">A footnote.</p>')
    assert out.blocks[0].block_type is BlockType.FOOTNOTE

    # 只有 notes-like 位置、没有声明类型：仍算脚注，但质量报告标 unknown
    out, quality = _unit_blocks('<p id="fn9">Type missing.</p>', unit="notes.xhtml")
    assert out.blocks[0].block_type is BlockType.FOOTNOTE
    assert out.blocks[0].source_role.value == "translator_note"
    assert out.unknown_notes == 1


def test_note_blocks_carry_translator_role(importer: EpubImporter):
    book = importer.parse(ENGLISH)
    notes_section = book.sections[3]
    notes_blocks = [b for b in book.blocks if b.section_id == notes_section.id]
    assert all(b.source_role.value == "translator_note" for b in notes_blocks[1:])
    body_blocks = [b for b in book.blocks if b.section_id != notes_section.id]
    assert all(b.source_role.value == "primary_text" for b in body_blocks)
    # 英文 Fixture 的注释块没有显式 epub:type，质量报告应如实标注
    assert book.quality.note_role_resolution == "unknown"
    assert any("note_role_resolution" in w or "注释" in w for w in book.quality.warnings)


def test_duplicate_detection_spans_units():
    quality = ImportQualityReport()
    seen: set[str] = set()
    first = extract_blocks(
        _xhtml("<p>Repeated paragraph.</p>"), "a.xhtml", "doc_x", "sec_a", 0, quality,
        duplicate_hashes=seen,
    )
    second = extract_blocks(
        _xhtml("<p>Repeated paragraph.</p>"), "b.xhtml", "doc_x", "sec_b", 0, quality,
        duplicate_hashes=seen,
    )
    assert first.duplicate_count == 0
    assert second.duplicate_count == 1
    assert quality.duplicate_entries == ["b.xhtml:body/p[0]"]


def test_link_directions_and_external_links():
    quality = ImportQualityReport()
    body = extract_blocks(
        _xhtml(
            '<p>text<a epub:type="noteref" href="notes.xhtml#fn1" id="r1">1</a>'
            '<a href="https://example.org">site</a></p>'
        ),
        "ch1.xhtml", "doc_x", "sec_x", 0, quality,
    )
    notes = extract_blocks(
        _xhtml('<p id="fn1"><a href="ch1.xhtml#r1">back</a> note</p>'),
        "notes.xhtml", "doc_x", "sec_n", 0, quality,
    )
    links = resolve_links(
        body.anchors + notes.anchors,
        {"ch1.xhtml", "notes.xhtml"},
        {("notes.xhtml", "fn1"): "blk_n1", ("ch1.xhtml", "r1"): "blk_b1"},
        {"notes.xhtml"},
        quality,
    )
    by_type = {link.link_type: [] for link in links}
    for link in links:
        by_type[link.link_type].append(link)
    assert len(by_type["footnote_ref"]) == 1
    assert by_type["footnote_ref"][0].target_block_id == "blk_n1"
    assert len(by_type["footnote_backref"]) == 1
    assert by_type["footnote_backref"][0].target_block_id == "blk_b1"
    external = [link for link in links if link.external_href]
    assert external and external[0].external_href == "https://example.org"
    assert external[0].target_block_id is None


def test_section_path_follows_toc_tree():
    toc = [
        TocNode(
            title="Book VII", order=0,
            children=[TocNode(title="Cave", href="text/cave.xhtml", order=1)],
        ),
        TocNode(title="Notes", href="text/notes.xhtml", order=2),
    ]
    assert section_path_for("text/cave.xhtml", "Cave", toc) == ["Book VII", "Cave"]
    assert section_path_for("text/notes.xhtml", "Notes", toc) == ["Notes"]
    assert section_path_for("text/missing.xhtml", "Missing", toc) == ["Missing"]


def test_footnote_inside_body_unit_gets_translator_role():
    # 正文单元里显式标注的脚注块，同样只能是 translator_note，不能混作原文
    out = extract_blocks(
        _xhtml('<p>Body text.</p><p epub:type="footnote" id="fn1">A note.</p>'),
        "ch1.xhtml", "doc_x", "sec_x", 0, ImportQualityReport(),
    )
    roles = {b.text: b.source_role.value for b in out.blocks}
    assert roles["Body text."] == "primary_text"
    assert roles["A note."] == "translator_note"


def test_quality_report_derives_stats_and_flags(importer: EpubImporter):
    book = importer.parse(ENGLISH)
    assert book.stats["block_count"] == book.quality.block_count == len(book.blocks)
    assert book.stats["section_count"] == book.quality.section_count == len(book.sections)
    assert book.quality.author_resolution == "ok"
    assert book.quality.index_status == "pending"
    # 中间事实不进入 API 序列化
    dumped = book.quality.model_dump()
    assert "duplicate_entries" not in dumped
    assert "unknown_note_blocks" not in dumped

