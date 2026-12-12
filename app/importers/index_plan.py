"""XHTML → Block/链接/质量统计（DEVELOPMENT_SPEC 第 7.3、7.4 节）。

输入是单个 Spine 单元的 XHTML 字节与所属 section；输出 `ParsedBlock` 列表、链接锚点
与真实统计。不读写数据库。

Block 提取规则（保守、可测试）：
- `h1`–`h6` → `heading`
- `p` / `pre` / `dt` / `dd` / `figcaption` → `paragraph`
- `blockquote` 内含其他块级元素时递归；否则整体为 `quote`
- `table` → `table`（整表文本，不拆单元格）
- `li` 含其他块级元素时递归；否则 `paragraph`
- 其余容器（div/section/article/ul/ol/…）递归；`script/style/head` 跳过

脚注判定（任一命中）：
- 祖先的 `epub:type` 含 `footnote`/`rearnotes`/`note`
- 祖先或本元素的 `id` 匹配 `notes|footnotes|注释|脚注`
- 单元 href 的文件名匹配 `notes|footnotes|注释|脚注`（由调用方传入 `notes_like`）

文本规范化只合并空白（见 `base.normalize_text`）；`Block.text` 是 Span 坐标的唯一基准。
"""

import posixpath
import re
from dataclasses import dataclass, field
from typing import Literal

from lxml import etree, html

from app.domain.enums import BlockType
from app.domain.spans import text_hash
from app.importers.base import (
    ImportQualityReport,
    ParsedBlock,
    ParsedLink,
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
_NOTES_NAME = re.compile(r"(?i)(notes?|footnotes?|rearnotes|注释|脚注)")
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


def _text_of(el: etree._Element) -> str:
    # "" 连接而不是 " "：避免在脚注锚点两侧、CJK 文本中引入额外空格。
    return normalize_text("".join(el.itertext()))


def _has_block_child(el: etree._Element) -> bool:
    return any(_local(child) in _BLOCK_TAGS for child in el)


def _is_notes_context(el: etree._Element) -> bool:
    current: etree._Element | None = el
    while current is not None:
        if "footnote" in _epub_type(current) or "rearnote" in _epub_type(current):
            return True
        element_id = (current.get("id") or "").strip()
        if element_id and _NOTES_NAME.search(element_id):
            return True
        current = current.getparent()
    return False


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


@dataclass
class UnitExtraction:
    blocks: list[ParsedBlock] = field(default_factory=list)
    anchors: list[RawAnchor] = field(default_factory=list)
    # 元素 id → block_id，包含块元素内部的锚点 id（如脚注的 fnref），用于 fragment 定位
    element_ids: list[tuple[str, str]] = field(default_factory=list)
    first_heading: str | None = None
    table_count: int = 0
    image_count: int = 0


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
) -> UnitExtraction:
    """提取一个 Spine 单元的 Block；同文重复文本记录到 `quality.duplicate_blocks`。"""
    root, parse_warning = parse_xhtml(raw)
    if parse_warning and parse_warning not in quality.warnings:
        quality.warnings.append(parse_warning)

    notes_like = bool(_NOTES_NAME.search(posixpath.splitext(posixpath.basename(unit_href))[0]))
    out = UnitExtraction()
    hashes_seen: set[str] = set()
    order = reading_order_start

    def add_block(el: etree._Element, block_type: BlockType, in_blockquote: bool) -> None:
        nonlocal order
        text = _text_of(el)
        if not text:
            return
        text_hashed = text_hash(text)
        if text_hashed in hashes_seen:
            quality.duplicate_blocks.append(f"{unit_href}:{_dom_path(el)}")
        hashes_seen.add(text_hashed)
        dom = _dom_path(el)
        block = ParsedBlock(
            id=block_id_for(document_id, unit_href, dom, text_hashed),
            section_id=section_id,
            reading_order=order,
            block_type=block_type,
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
            in_notes = notes_like or _is_notes_context(el)
            if in_notes:
                add_block(el, BlockType.FOOTNOTE, in_blockquote)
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
    """
    links: list[ParsedLink] = []
    for anchor in anchors:
        href = anchor.href.strip()
        if href.startswith(("http://", "https://", "mailto:", "ftp://")):
            links.append(
                ParsedLink(
                    source_block_id=anchor.source_block_id,
                    source_spine_href=anchor.source_href,
                    link_type="external",
                )
            )
            continue
        target_href, fragment = normalize_href(anchor.source_href, href)
        target_block_id = None
        if fragment:
            target_block_id = block_ids_by_fragment.get((target_href, fragment))
        is_notes_target = target_href in notes_like_href
        is_notes_source = anchor.source_href in notes_like_href
        link_type: Literal["footnote", "reference"] = (
            "footnote" if anchor.is_noteref or is_notes_target or (is_notes_source and fragment)
            else "reference"
        )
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
        if link_type == "footnote" and target_block_id is None:
            quality.orphan_notes.append(f"{anchor.source_href}#{fragment or ''}")
    return links


def notes_like_units(unit_hrefs: list[str]) -> set[str]:
    return {
        href
        for href in unit_hrefs
        if _NOTES_NAME.search(posixpath.splitext(posixpath.basename(href))[0])
    }
