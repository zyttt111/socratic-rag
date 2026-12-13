"""生成 Gate A 测试用 EPUB Fixture。

用法：uv run python tests/fixtures/build_fixtures.py
输出（随仓库提交）：
  tests/fixtures/plato_republic_jowett_excerpt.epub
  tests/fixtures/zhuangzi_inner_chapters_excerpt.epub

两本都只收录公共领域原文；来源与许可见同目录 README.md。
生成脚本只使用标准库与 EbookLib，不访问网络；测试直接读取已提交的二进制，
不依赖本脚本运行（脚本用于审查与重新生成）。

M1/M2 将依赖的结构特征：
- 英文书：NCX 目录顺序与 Spine 阅读顺序不同；Book VII 下有多级目录；正文与 Notes 互链。
- 中文书：只有 Nav、缺 NCX；含一个空章节；正文为 CJK。
"""

import datetime
import re
import zipfile
from pathlib import Path
from zipfile import ZipInfo

from ebooklib import epub
from lxml import etree

FIXTURES_DIR = Path(__file__).resolve().parent
ENGLISH_OUT = FIXTURES_DIR / "plato_republic_jowett_excerpt.epub"
CHINESE_OUT = FIXTURES_DIR / "zhuangzi_inner_chapters_excerpt.epub"

XHTML_SHELL = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml"
      xmlns:epub="http://www.idpf.org/2007/ops"
      xml:lang="{lang}" lang="{lang}">
  <head>
    <title>{title}</title>
    <meta charset="utf-8"/>
  </head>
  <body>
{body}
  </body>
</html>
"""


def _add_chapter(
    book: epub.EpubBook,
    unit: str,
    title: str,
    paragraphs: list[str],
    lang: str,
) -> epub.EpubHtml:
    """把段落列表包进最小 XHTML 壳；空列表得到真正的空章节（供质量报告使用）。

    段落已是 HTML 片段（h1/p/a），这里不再转义，避免破坏脚注链接。
    """
    body = "\n".join(f"      {p}" for p in paragraphs)
    if not paragraphs:
        body = ""
    chapter = epub.EpubHtml(title=title, file_name=f"text/{unit}.xhtml", lang=lang, uid=unit)
    chapter.content = XHTML_SHELL.format(lang=lang, title=title, body=body)
    book.add_item(chapter)
    return chapter


# ---------------------------------------------------------------------------
# 英文：Jowett 译《理想国》节选（1892，公共领域），仅用于结构测试
# 结构特征：多级目录；Nav 顺序与 Spine 阅读顺序不同；正文脚注引用。
# ---------------------------------------------------------------------------

ENGLISH_PARAGRAPHS = {
    "book1": [
        "<h1>Book I. Introduction</h1>",
        "<p>Socrates and Glaucon went down to the Piraeus to see the festival.</p>",
        '<p>"Tell me, Cephalus," said Socrates, "what do you consider the greatest '
        'good of a very rich man?"'
        '<a epub:type="noteref" href="notes.xhtml#fn1" id="fnref1">1</a></p>',
        "<p>Cephalus answered that the possession of a good conscience is the fairest "
        "gift of old age.</p>",
    ],
    "book7_cave": [
        "<h1>Book VII. The Allegory of the Cave</h1>",
        "<p>And now, I said, let me show in a figure how far our nature is enlightened "
        "or unenlightened.</p>",
        "<p>Behold! human beings living in an underground den, which has a mouth open "
        "towards the light and reaching all along the den.</p>",
        "<p>Here they have been from their childhood, and have their legs and necks "
        "chained so that they cannot move, and can only see before them, being "
        "prevented by the chains from turning round their heads.</p>",
        "<p>Above and behind them a fire is blazing at a distance, and between the fire "
        "and the prisoners there is a raised way; and you will see, if you look, a low "
        "wall built along the way, like the screen which marionette players have in "
        "front of them.</p>",
        "<p>To them, I said, the truth would be literally nothing but the shadows of "
        "the images.</p>",
        "<p>And when one of them is liberated and compelled suddenly to stand up and "
        "turn his neck round and walk and look towards the light, he will suffer sharp "
        "pains.</p>",
        "<p>He will be unable to see the realities of which in his former state he had "
        "seen the shadows; and then conceive someone saying to him that what he saw "
        "before was an illusion."
        '<a epub:type="noteref" href="notes.xhtml#fn2" id="fnref2">2</a></p>',
    ],
    "book7_good": [
        "<h1>Book VII. The Idea of the Good</h1>",
        "<p>And you may further imagine that his instructor is pointing to the objects "
        "as they pass and requiring him to name them, — will he not be perplexed?</p>",
        "<p>Will he not fancy that the shadows which he formerly saw are truer than the "
        "objects which are now shown to him?</p>",
        "<p>The prison-house is the world of sight, the light of the fire is the sun, "
        "and you will not misapprehend me if you interpret the journey upwards to be "
        "the ascent of the soul into the intellectual world.</p>",
    ],
    "notes": [
        "<h1>Notes</h1>",
        '<p id="fn1"><a href="book1.xhtml#fnref1">1.</a> The scene is the house of '
        "Cephalus at the Piraeus.</p>",
        '<p id="fn2"><a href="book7_cave.xhtml#fnref2">2.</a> Compare the image of the '
        "cave with the divided line.</p>",
    ],
}

# 章节标题（Nav/NCX 的 label，与正文 h1 一致；不用于显示正文）
ENGLISH_TITLES = {
    "book1": "Book I. Introduction",
    "book7_cave": "Book VII. The Allegory of the Cave",
    "book7_good": "Book VII. The Idea of the Good",
    "notes": "Notes",
}

# Spine 阅读顺序：Book I → Cave → Good → Notes
ENGLISH_SPINE_UNITS = ("book1", "book7_cave", "book7_good", "notes")


def _build_english() -> epub.EpubBook:
    book = epub.EpubBook()
    book.set_identifier("fixture-plato-republic-jowett-excerpt")
    book.set_title("Selections from The Republic of Plato (Jowett translation)")
    book.set_language("en")
    book.add_author("Plato; translated by Benjamin Jowett")
    book.add_metadata("DC", "source", "The Republic of Plato, Jowett translation (1892)")
    book.add_metadata("DC", "rights", "Public domain (Jowett translation, 1892)")
    _attach_epub2_cover(book, "images/cover.png", rgb=(222, 196, 156))

    chapters = {
        unit: _add_chapter(book, unit, ENGLISH_TITLES[unit], ENGLISH_PARAGRAPHS[unit], "en")
        for unit in ENGLISH_SPINE_UNITS
    }

    nav = epub.EpubNav()
    ncx = epub.EpubNcx()
    book.add_item(nav)
    book.add_item(ncx)

    # TOC 顺序故意与 spine 不同：先列 Book VII（含子目录），再列 Book I，最后 Notes。
    # 多级目录由 (Section, children) 表示；M1 必须分别保存"目录顺序"与"阅读顺序"，
    # 不能因为两者不一致就丢掉其一。
    book.toc = (
        (epub.Section("Book VII"), (chapters["book7_good"], chapters["book7_cave"])),
        chapters["book1"],
        chapters["notes"],
    )
    book.spine = [nav, *(chapters[unit] for unit in ENGLISH_SPINE_UNITS)]
    return book


# ---------------------------------------------------------------------------
# 中文：《庄子·内篇》原文节选（公共领域），无 NCX、含一个空章节
# ---------------------------------------------------------------------------

CHINESE_PARAGRAPHS = {
    "xiaoyao": [
        "<h1>逍遥游</h1>",
        "<p>北冥有鱼，其名为鲲。鲲之大，不知其几千里也。化而为鸟，其名为鹏。</p>",
        "<p>鹏之背，不知其几千里也；怒而飞，其翼若垂天之云。</p>",
        "<p>是鸟也，海运则将徙于南冥。南冥者，天池也。</p>",
        "<p>且夫水之积也不厚，则其负大舟也无力。</p>",
    ],
    "qiwu": [
        "<h1>齐物论</h1>",
        "<p>南郭子綦隐机而坐，仰天而嘘，荅焉似丧其耦。</p>",
        "<p>今者吾丧我，汝知之乎？女闻人籁而未闻地籁，女闻地籁而未闻天籁夫！</p>",
        "<p>道隐于小成，言隐于荣华。</p>",
    ],
    # 空章节：没有任何文本块，用于导入质量报告 empty_sections
    "yangsheng": [],
}


CHINESE_TITLES = {
    "xiaoyao": "逍遥游",
    "qiwu": "齐物论",
    "yangsheng": "养生主（节选）",
}


def _build_chinese() -> epub.EpubBook:
    book = epub.EpubBook()
    book.set_identifier("fixture-zhuangzi-inner-chapters-excerpt")
    book.set_title("庄子·内篇（节选）")
    book.set_language("zh")
    book.add_author("庄周")
    book.add_metadata("DC", "rights", "Public domain: classical Chinese text")
    # EPUB3 封面：manifest `properties="cover-image"` 在 _build_chinese 末尾补写。
    image = epub.EpubItem(
        uid="cover-image", file_name="images/cover.png", media_type="image/png"
    )
    image.content = _solid_png(240, 320, rgb=(178, 196, 178))
    book.add_item(image)

    chapters = {
        unit: _add_chapter(book, unit, CHINESE_TITLES[unit], paras, "zh")
        for unit, paras in CHINESE_PARAGRAPHS.items()
    }

    nav = epub.EpubNav()
    book.add_item(nav)
    # 不添加 EpubNcx，模拟只有 Nav 的 EPUB3 输入。
    book.toc = (
        chapters["xiaoyao"],
        chapters["qiwu"],
        chapters["yangsheng"],
    )
    book.spine = [nav, chapters["xiaoyao"], chapters["qiwu"], chapters["yangsheng"]]
    _add_epub3_cover_property_in_memory(book)
    return book


def _add_epub3_cover_property_in_memory(book: epub.EpubBook) -> None:
    """EbookLib 没有"仅标记 properties"的 API；这里给 EpubItem 打上属性。

    writer.py 在写 OPF 时会读取 `item.properties` 并写成
    `<item href="images/cover.png" media-type="image/png" properties="cover-image"/>`。
    """
    cover = book.get_item_with_id("cover-image")
    cover.properties = ["cover-image"]


def _strip_ncx_reference(epub_path: Path) -> None:
    """构造只有 Nav 的 EPUB（缺 NCX），并保持 OPF manifest/spine 自洽。

    EbookLib 写盘时不会为未显式 add_item 的 EpubNav 生成文件（即使它在 manifest 里），
    因此按模板自行写出 nav.xhtml；随后移除 NCX 文件及其 manifest 条目。
    """
    with zipfile.ZipFile(epub_path) as zin:
        items = {name: zin.read(name) for name in zin.namelist()}

    tree = etree.fromstring(items["EPUB/content.opf"])
    ns = {"opf": "http://www.idpf.org/2007/opf"}

    # 1) 用已注册的 nav 模板生成 nav.xhtml（含 toc 与 landmarks）
    nav_bytes = _render_nav(items, items["EPUB/content.opf"])
    items["EPUB/nav.xhtml"] = nav_bytes

    # 2) 移除 NCX：spine 的 toc 属性、manifest 条目、Zip 文件
    for spine in tree.xpath("//opf:spine", namespaces=ns):
        spine.attrib.pop("toc", None)
    for item in tree.xpath(
        "//opf:manifest/opf:item[@media-type='application/x-dtbncx+xml']", namespaces=ns
    ):
        item.getparent().remove(item)
    items.pop("EPUB/toc.ncx", None)
    items["EPUB/content.opf"] = etree.tostring(
        tree, xml_declaration=True, encoding="utf-8"
    )

    with zipfile.ZipFile(epub_path, "w") as zout:
        zout.writestr(zipfile.ZipInfo("mimetype"), items.pop("mimetype"),
                      compress_type=zipfile.ZIP_STORED)
        for name, data in items.items():
            zout.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)


def _render_nav(items: dict[str, bytes], opf_bytes: bytes) -> bytes:
    """按 content.opf 的 manifest 生成最小 EPUB3 nav；标题取该单元首个 h1。"""
    tree = etree.fromstring(opf_bytes)
    ns = {"opf": "http://www.idpf.org/2007/opf"}
    spine_ids = [x.get("idref") for x in tree.xpath("//opf:itemref", namespaces=ns)]
    manifest = {
        x.get("id"): x.get("href")
        for x in tree.xpath("//opf:manifest/opf:item", namespaces=ns)
    }

    def first_heading(entry_name: str) -> str | None:
        raw = items.get(f"EPUB/{entry_name}")
        if raw is None:
            return None
        match = re.search(rb"<h1>(.*?)</h1>", raw, flags=re.S)
        return match.group(1).decode("utf-8").strip() if match else None

    nav = etree.Element(
        "{http://www.w3.org/1999/xhtml}html",
        nsmap={
            None: "http://www.w3.org/1999/xhtml",
            "epub": "http://www.idpf.org/2007/ops",
        },
    )
    head = etree.SubElement(nav, "{http://www.w3.org/1999/xhtml}head")
    etree.SubElement(head, "{http://www.w3.org/1999/xhtml}title").text = "目录"
    body = etree.SubElement(nav, "{http://www.w3.org/1999/xhtml}body")
    nav_el = etree.SubElement(
        body,
        "{http://www.w3.org/1999/xhtml}nav",
        {"{http://www.idpf.org/2007/ops}type": "toc"},
    )
    ol = etree.SubElement(nav_el, "{http://www.w3.org/1999/xhtml}ol")
    for idref in spine_ids:
        href = manifest.get(idref)
        if not href or idref == "nav":
            continue
        li = etree.SubElement(ol, "{http://www.w3.org/1999/xhtml}li")
        a = etree.SubElement(
            li, "{http://www.w3.org/1999/xhtml}a", {"href": href}
        )
        a.text = first_heading(href) or Path(href).stem
    return etree.tostring(nav, xml_declaration=True, encoding="utf-8", pretty_print=True)


def _normalize_zip_timestamps(epub_path: Path, mtime: datetime.datetime) -> None:
    """EbookLib 写入 mimetype 时未使用固定 mtime，这里统一重写 ZIP 时间戳，保证可复现。

    可复现生成的价值：Fixture 变更可以在 code review 中以字节 diff 审查，
    CI 也能比对"脚本生成的版本 == 提交的版本"。
    """
    date_time = (mtime.year, mtime.month, mtime.day, mtime.hour, mtime.minute, mtime.second)
    with zipfile.ZipFile(epub_path) as zin:
        entries = [(info.filename, info.compress_type, zin.read(info.filename))
                   for info in zin.infolist()]

    with zipfile.ZipFile(epub_path, "w") as zout:
        for name, compress_type, data in entries:
            zout.writestr(ZipInfo(name, date_time=date_time), data, compress_type=compress_type)


EPUB_NS = "http://www.idpf.org/2007/opf"


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """生成纯色 PNG（标准库 zlib，无 Pillow 依赖）。

    Fixture 封面刻意用纯色而非真实图像：它是公共领域测试样本，
    不引入任何图片来源与许可问题；像素内容不影响封面链路测试。
    """
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    row = b"\x00" + bytes(rgb) * width  # filter byte 0 + RGB 像素
    raw = row * height
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )
    return png


def _attach_epub2_cover(book: epub.EpubBook, image_name: str, rgb: tuple[int, int, int]) -> None:
    """EPUB2 风格封面：`<meta name="cover" content="cover-image">`。

    手工写 manifest 而不是 `book.set_cover()`：后者会追加一个非 linear 的
    cover.xhtml 到 spine，改变 M1 用来验证"目录顺序 ≠ Spine 顺序"的 fixture 结构。
    """
    image = epub.EpubItem(
        uid="cover-image", file_name=image_name, media_type="image/png"
    )
    image.content = _solid_png(240, 320, rgb)
    book.add_item(image)
    book.add_metadata(None, "meta", "", {"name": "cover", "content": "cover-image"})


def _add_epub3_cover_property(epub_path: Path) -> None:
    """已不需要：properties 在内存里打标。若未来 EbookLib 改行为，可复用此函数。"""
    raise NotImplementedError


def main() -> None:
    # 固定 mtime，重复生成得到字节一致的输出。
    fixed_mtime = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    options = {"mtime": fixed_mtime}

    epub.write_epub(ENGLISH_OUT, _build_english(), options)
    epub.write_epub(CHINESE_OUT, _build_chinese(), options)
    _strip_ncx_reference(CHINESE_OUT)

    for path in (ENGLISH_OUT, CHINESE_OUT):
        _normalize_zip_timestamps(path, fixed_mtime)
        print(f"{path.name}: {path.stat().st_size} bytes")


if __name__ == "__main__":
    main()
