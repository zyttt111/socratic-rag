"""XHTML → Block/链接/质量统计（DEVELOPMENT_SPEC 第 7.3、7.4 节，v1.1）。

输入是单个 Spine 单元的 XHTML 字节与所属 section；输出 `ParsedBlock` 列表、链接锚点
与真实统计。不读写数据库。

Block 提取规则（保守、可测试）：
- `h1`–`h6` → `heading`
- `p` / `pre` / `dt` / `dd` / `figcaption` → `paragraph`
- `blockquote` 内含其他块级元素时递归；否则整体为 `quote`
- `table` → `table`（整表文本，不拆单元格）
- `li` 含其他块级元素时递归；否则 `paragraph`
- 其余容器（div/section/article/ul/ol/…）递归；`script/style/head` 跳过

注释判定（v1.1，任一命中）：
- 祖先或本元素的 `epub:type` 含 `footnote` / `endnote` / `rearnote` / `note`
- 祖先或本元素的 `id` 匹配 `notes|footnotes|endnotes|注释|脚注`
- 单元 href 的文件名匹配 `notes|footnotes|endnotes|注释|脚注`（由调用方传入 `notes_like`）

`epub:type=footnote` → `BlockType.FOOTNOTE`；`endnote` / `rearnote` → `BlockType.ENDNOTE`；
只有 notes-like 单元 / id 命中而无法确定类型时记为 `FOOTNOTE` 并写
`quality.note_role_resolution=unknown`（不静默当成正文）。

`source_role`（v1.1）：
- 注释单元 / 注释上下文中的 Block → `translator_note`（译本自带的注释）
- 其余正文 Block → `primary_text`

文本规范化只合并空白（见 `base.normalize_text`）；`Block.text` 是 Span 坐标的唯一基准。
"""

import posixpath
import re
from dataclasses import dataclass, field
from typing import Literal

from lxml import etree, html

from app.domain.enums import BlockType, SourceRole
from app.domain.spans import text_hash
from app.importers.base import (
    ImportQualityReport,
    ParsedBlock,
    ParsedLink,
    TocNode,
    block_id_for,
    normalize_text,
)
from app.importers.structure import OPS_NS, normalize_href

_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_PARAGRAPH_TAGS = frozenset({"p", "pre", "dt", "dd"})
_RECURSE_TAGS = frozenset({
    "div", "section", "article", "main", "body", "ul", "ol", "tr", "tbody",
    "thead", "tfoot", "td", "th", "dl", "figure", "header", "footer", "aside",
})
_SKIP_TAGS = frozenset({"head", "script", "style", "nav", "meta", "link", "title"})
_UNHANDLED_TAGS = frozenset({
    "img", "svg", "audio", "video", "iframe", "object", "embed", "math", "canvas", "form",
})
_NOTES_NAME = re.compile(r"(?i)(notes?|footnotes?|endnotes?|rearnotes?|注释|脚注)")
_BLOCK_TAGS = _HEADING_TAGS | _PARAGRAPH_TAGS | _RECURSE_TAGS | {
    "table", "li", "caption", "blockquote", "figcaption",
}

_XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)


def _local(el: etree._Element) -> str:
    tag = el.tag
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def _epub_type(el: etree._Element) -> str:
    return (el.get(f"{{{OPS_NS}}}type") or "").lower()


def _iter_text(el: etree._Element):
    """按文档顺序产出文本，跳过 script/style/head 等不可见标签的内容。"""
    if _local(el) in _SKIP_TAGS:
        return
    if el.text:
        yield el.text
    for child in el:
        yield from _iter_text(child)
        if child.tail:
            yield child.tail


def _text_of(el: etree._Element) -> str:
    # "" 连接而不是 " "：避免在脚注锚点两侧、CJK 文本中引入额外空格。
    return normalize_text("".join(_iter_text(el)))


def _has_block_child(el: etree._Element) -> bool:
    return any(_local(child) in _BLOCK_TAGS for child in el)


def _note_kind(el: etree._Element) -> Literal["footnote", "endnote", "unknown"] | None:
    """沿祖先查找注释类型：返回 `footnote` / `endnote` / `unknown` / None。

    `unknown` 表示语境像注释（id 或祖先 id 命中）但没有显式 `epub:type`；
    调用方据此写质量报告，而不是静默归类。
    """
    current: etree._Element | None = el
    notes_like_context = False
    while current is not None:
        ep_type = _epub_type(current)
        tokens = set(ep_type.replace(":", " ").split())
        if "footnote" in tokens or "noteref" in tokens:
            return "footnote"
        if "endnote" in tokens or "rearnote" in tokens:
            return "endnote"
        if "note" in tokens:
            return "unknown"
        element_id = (current.get("id") or "").strip()
        if element_id and _NOTES_NAME.search(element_id):
            notes_like_context = True
        current = current.getparent()
    return "unknown" if notes_like_context else None


def _dom_path(el: etree._Element) -> str:
    """标签 + 同名兄弟索引，例如 `body/div[0]/p[1]`；与文档内容一一对应。"""
    parts: list[str] = []
    current: etree._Element = el
    while current is not None and _local(current) != "body":
        parent = current.getparent()
        if parent is None:
            break
        tag = _local(current)
        same = [child for child in parent if _local(child) == tag]
        parts.append(f"{tag}[{same.index(current)}]")
        current = parent
    return "body/" + "/".join(reversed(parts))


def _xpath(el: etree._Element) -> str:
    try:
        path = el.getroottree().getpath(el)
    except (AssertionError, ValueError):
        return ""
    return path


@dataclass
class RawAnchor:
    href: str
    source_block_id: str
    source_href: str
    is_noteref: bool
    in_note: bool


@dataclass
class UnitExtraction:
    blocks: list[ParsedBlock] = field(default_factory=list)
    anchors: list[RawAnchor] = field(default_factory=list)
    # 元素 id → block_id，包含块元素内部的锚点 id（如脚注的 fnref），用于 fragment 定位
    element_ids: list[tuple[str, str]] = field(default_factory=list)
    first_heading: str | None = None
    table_count: int = 0
    image_count: int = 0
    has_footnotes: bool = False
    has_endnotes: bool = False
    unknown_notes: int = 0
    duplicate_count: int = 0
    duplicate_entries: list[str] = field(default_factory=list)


def parse_xhtml(raw: bytes) -> tuple[etree._Element, str | None]:
    """优先按 XML 解析；失败时回退 HTML 解析器并返回警告文本。"""
    try:
        return etree.fromstring(raw, parser=_XML_PARSER), None
    except etree.XMLSyntaxError:
        pass
    try:
        root = html.fromstring(raw)
    except etree.ParserError as exc:
        raise ValueError(f"无法解析 XHTML：{exc}") from exc
    return root, "XHTML 不是合法 XML，已按 HTML 解析；坐标仍基于提取后的纯文本。"


def extract_blocks(
    raw: bytes,
    unit_href: str,
    document_id: str,
    section_id: str,
    reading_order_start: int,
    quality: ImportQualityReport,
    duplicate_hashes: set[str] | None = None,
    collect_duplicates: bool = True,
) -> UnitExtraction:
    """提取一个 Spine 单元的 Block。

    重复文本检测（v1.1）：
    - `duplicate_hashes` 是调用方维护的**文档级**集合，跨单元复用；
    - `collect_duplicates=False` 时只登记哈希、不写质量报告（用于预扫描，见
      `epub_importer._collect_units`），避免同一重复被报告两次。

    注释单元（notes-like）里的 Block 一律 `source_role=translator_note`。
    """
    root, parse_warning = parse_xhtml(raw)
    if parse_warning and parse_warning not in quality.warnings:
        quality.warnings.append(parse_warning)

    notes_like = bool(_NOTES_NAME.search(posixpath.splitext(posixpath.basename(unit_href))[0]))
    seen = duplicate_hashes if duplicate_hashes is not None else set()
    out = UnitExtraction()
    order = reading_order_start

    def add_block(
        el: etree._Element,
        block_type: BlockType,
        in_blockquote: bool,
        note_explicit: bool = True,
    ) -> None:
        nonlocal order
        text = _text_of(el)
        if not text:
            return
        text_hashed = text_hash(text)
        if text_hashed in seen:
            out.duplicate_count += 1
            if collect_duplicates:
                entry = f"{unit_href}:{_dom_path(el)}"
                out.duplicate_entries.append(entry)
                quality.duplicate_entries.append(entry)
        seen.add(text_hashed)
        dom = _dom_path(el)
        block = ParsedBlock(
            id=block_id_for(document_id, unit_href, dom, text_hashed),
            section_id=section_id,
            reading_order=order,
            block_type=block_type,
            source_role=(
                SourceRole.TRANSLATOR_NOTE
                if notes_like or block_type in (BlockType.FOOTNOTE, BlockType.ENDNOTE)
                else SourceRole.PRIMARY_TEXT
            ),
            text=text,
            text_hash=text_hashed,
            source_locator={
                "spine_href": unit_href,
                "dom_path": dom,
                "xpath": _xpath(el),
                "element_id": el.get("id"),
            },
        )
        order += 1
        out.blocks.append(block)
        if block_type is BlockType.HEADING and out.first_heading is None:
            out.first_heading = text
        if block_type is BlockType.FOOTNOTE:
            out.has_footnotes = True
        elif block_type is BlockType.ENDNOTE:
            out.has_endnotes = True
        if block_type in (BlockType.FOOTNOTE, BlockType.ENDNOTE) and not note_explicit:
            out.unknown_notes += 1
        for node in el.iter():
            element_id = node.get("id") if hasattr(node, "get") else None
            if element_id:
                out.element_ids.append((element_id, block.id))
        for anchor in el.xpath(".//*[local-name()='a'][@href]"):
            href = anchor.get("href") or ""
            if not href:
                continue
            out.anchors.append(
                RawAnchor(
                    href=href,
                    source_block_id=block.id,
                    source_href=unit_href,
                    is_noteref="noteref" in _epub_type(anchor),
                    in_note=notes_like or bool(_note_kind(el)),
                )
            )

    def walk(el: etree._Element, in_blockquote: bool) -> None:
        tag = _local(el)
        if tag in _SKIP_TAGS:
            return
        if tag in _UNHANDLED_TAGS:
            quality.unhandled_html_tags[tag] = quality.unhandled_html_tags.get(tag, 0) + 1
            if tag == "img":
                out.image_count += 1
            return
        if tag == "table":
            out.table_count += 1
            if _text_of(el):
                add_block(el, BlockType.TABLE, in_blockquote)
            return
        if tag in _HEADING_TAGS:
            add_block(el, BlockType.HEADING, in_blockquote)
            return
        if tag in ("html", "body"):
            # 部分 XHTML 没有显式 <body>；html 根也需递归，否则整书 0 Block
            for child in el:
                walk(child, in_blockquote)
            return
        if tag == "blockquote":
            if _has_block_child(el):
                for child in el:
                    walk(child, True)
            else:
                add_block(el, BlockType.QUOTE, True)
            return
        if tag in _PARAGRAPH_TAGS or tag in {"li", "caption", "figcaption"}:
            if _has_block_child(el):
                for child in el:
                    walk(child, in_blockquote)
                return
            explicit = _note_kind(el)
            if explicit == "endnote":
                add_block(el, BlockType.ENDNOTE, in_blockquote, note_explicit=True)
            elif explicit == "footnote":
                add_block(el, BlockType.FOOTNOTE, in_blockquote, note_explicit=True)
            elif explicit == "unknown" or notes_like:
                # notes-like 单元或 id 命中：没有显式类型时归为脚注，
                # 但如实计为“类型未判定”，不静默当成正文。
                add_block(el, BlockType.FOOTNOTE, in_blockquote, note_explicit=False)
            elif in_blockquote:
                add_block(el, BlockType.QUOTE, True)
            else:
                add_block(el, BlockType.PARAGRAPH, in_blockquote)
            return
        for child in el:
            walk(child, in_blockquote)

    walk(root, False)
    return out


def resolve_links(
    anchors: list[RawAnchor],
    unit_hrefs: set[str],
    block_ids_by_fragment: dict[tuple[str, str], str],
    notes_like_href: set[str],
    quality: ImportQualityReport,
) -> list[ParsedLink]:
    """把锚点解析为内部/外部链接；只挂接已解析单元的 Block。

    `block_ids_by_fragment`: (unit_href, element_id) → block_id，用于 fragment 定位
    （例如 `notes.xhtml#fn2` → Notes 单元中 id=fn2 的 Block）。

    v1.1 链接方向：
    - 正文 noteref 或指向 notes-like 单元 → `footnote_ref`
    - notes-like 单元指向正文 fragment → `footnote_backref`
    - 其余内部链接 → `reference`
    - 外部链接 → `reference` + `external_href`（不写 block_links）
    """
    links: list[ParsedLink] = []
    for anchor in anchors:
        href = anchor.href.strip()
        if href.startswith(("http://", "https://", "mailto:", "ftp://")):
            links.append(
                ParsedLink(
                    source_block_id=anchor.source_block_id,
                    source_spine_href=anchor.source_href,
                    link_type="reference",
                    external_href=href,
                )
            )
            continue
        target_href, fragment = normalize_href(anchor.source_href, href)
        target_block_id = None
        if fragment:
            target_block_id = block_ids_by_fragment.get((target_href, fragment))
        is_notes_target = target_href in notes_like_href
        is_notes_source = anchor.source_href in notes_like_href

        if is_notes_source and fragment and target_href not in notes_like_href:
            # 注释单元指向正文：脚注回链（先于 footnote_ref 判定，避免方向混淆）
            link_type = "footnote_backref"
        elif anchor.is_noteref or is_notes_target or anchor.in_note:
            link_type = "footnote_ref"
        else:
            link_type = "reference"

        links.append(
            ParsedLink(
                source_block_id=anchor.source_block_id,
                source_spine_href=anchor.source_href,
                target_spine_href=target_href if target_href in unit_hrefs else None,
                target_fragment=fragment,
                target_block_id=target_block_id,
                link_type=link_type,
            )
        )
        if link_type == "footnote_ref" and target_block_id is None:
            quality.orphan_notes.append(f"{anchor.source_href}#{fragment or ''}")
    return links


def notes_like_units(unit_hrefs: list[str]) -> set[str]:
    return {
        href
        for href in unit_hrefs
        if _NOTES_NAME.search(posixpath.splitext(posixpath.basename(href))[0])
    }


def section_path_for(section_href: str | None, section_title: str, toc: list[TocNode]) -> list[str]:
    """沿 TOC 推导展示路径（spec 6.3.1）；找不到时退回 `[section_title]`。"""
    if not section_href:
        return [section_title]

    def walk(nodes: list[TocNode], trail: list[str]) -> list[str] | None:
        for node in nodes:
            here = trail + ([node.title] if node.title else [])
            if node.href == section_href:
                return here
            found = walk(node.children, here)
            if found is not None:
                return found
        return None

    found = walk(toc, [])
    return found or [section_title]
