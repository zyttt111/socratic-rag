"""EPUB 结构解析：Container → OPF → Manifest/Spine → Nav/NCX → 目录树。

与 `app/importers/epub.py` 的分工：
- `epub.py` 负责文件级安全（ZIP、哈希、体量上限）；
- 本模块只接收"按名字读取 ZIP 条目"的回调，不直接接触文件系统。

路径约定：所有 `href` 都归一化为 **OPF 相对路径**（例如 `text/book1.xhtml`），
并去除 fragment。比较 Spine、Nav、NCX 时统一使用该形式，避免 `../` 与 `./` 差异。

失败策略：Container/OPF/Spine 缺失或不合法抛 `INVALID_EPUB`；
目录缺失或与 Spine 不一致只产生 warning/`unmatched_toc_items`，不中断导入。
"""

import posixpath
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from lxml import etree

from app.domain.enums import ImportErrorCode
from app.importers.base import BookImportError, CreatorRef, TocNode

OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
OPS_NS = "http://www.idpf.org/2007/ops"
CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
XHTML_NS = "http://www.w3.org/1999/xhtml"

ReadMember = Callable[[str], bytes]

# 封面只接受位图；SVG 即使安全也不引入额外解析面（spec 7.2 封面条款）。
COVER_MEDIA_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp", "image/tiff"}
)

_SAFE_XML = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)


@dataclass(frozen=True)
class ManifestItem:
    id: str
    href: str          # OPF 相对路径
    media_type: str
    properties: tuple[str, ...] = ()


@dataclass(frozen=True)
class SpineItem:
    href: str          # OPF 相对路径
    linear: bool = True


@dataclass
class Structure:
    opf_path: str
    opf_dir: str
    title: str | None
    creators: list[CreatorRef]
    language: str | None
    rights: str | None
    source_note: str | None
    manifest: dict[str, ManifestItem]
    spine: list[SpineItem]
    nav_href: str | None
    ncx_href: str | None
    cover_href: str | None = None   # 封面图片的 OPF 相对路径（EPUB2 meta 或 EPUB3 cover-image）
    warnings: list[str] = field(default_factory=list)

    def content_hrefs(self) -> list[str]:
        """按 Spine 顺序返回正文 XHTML 单元（排除 nav、非 XHTML、非线性条目）。"""
        hrefs = []
        for item in self.spine:
            if not item.linear:
                continue
            hrefs.append(item.href)
        return hrefs

    def image_count(self) -> int:
        return sum(1 for m in self.manifest.values() if m.media_type.startswith("image/"))


class EpubZipReader:
    """把 zipfile 包装成按名字读取条目的回调，并统一校验路径。"""

    def __init__(self, zf):  # noqa: ANN001 - zipfile.ZipFile
        self._zf = zf
        self._names = set(zf.namelist())

    def __call__(self, name: str) -> bytes:
        if name not in self._names:
            raise BookImportError(
                ImportErrorCode.INVALID_EPUB, f"EPUB 缺少条目：{name}", {"entry": name}
            )
        return self._zf.read(name)


def normalize_href(base_file: str, href: str) -> tuple[str, str | None]:
    """把相对 href 归一化为 OPF 相对路径，并返回 (path, fragment)。

    `base_file` 是包含该 href 的文件（OPF、Nav 或 NCX）的 OPF 相对路径。
    拒绝绝对路径与向上越界。ZIP 条目本身以路径穿越形式存在时由 `epub.inspect_zip`
    拦截；这里处理的是书籍内部链接。
    """
    path, _, fragment = href.partition("#")
    path = path.strip()
    if path.startswith("/") or "\\" in path:
        raise BookImportError(
            ImportErrorCode.INVALID_EPUB, f"不安全的资源路径：{href}", {"href": href}
        )
    base_dir = posixpath.dirname(base_file)
    if path in ("", "."):
        # 同文档 fragment（如 #fn1）或空链接：只定位到 base 文件本身
        return base_file, fragment or None
    resolved = posixpath.normpath(posixpath.join(base_dir, path))
    if posixpath.isabs(resolved) or resolved == ".." or resolved.startswith("../"):
        raise BookImportError(
            ImportErrorCode.INVALID_EPUB, f"资源路径越界：{href}", {"href": href}
        )
    return resolved, fragment or None


def read_container(read: ReadMember) -> str:
    """解析 META-INF/container.xml，返回 OPF 的 OPF 相对路径。"""
    raw = read("META-INF/container.xml")
    try:
        root = etree.fromstring(raw, parser=_SAFE_XML)
    except etree.XMLSyntaxError as exc:
        raise BookImportError(
            ImportErrorCode.INVALID_EPUB, "container.xml 不是合法 XML。"
        ) from exc
    rootfiles = root.findall(f".//{{{CONTAINER_NS}}}rootfile")
    for rootfile in rootfiles:
        full_path = rootfile.get("full-path")
        media = rootfile.get("media-type")
        if full_path and (media in (None, "application/oebps-package+xml")):
            path = posixpath.normpath(full_path)
            if path.startswith("../"):
                raise BookImportError(
                    ImportErrorCode.INVALID_EPUB, "OPF 路径越过 EPUB 根目录。"
                )
            return path
    raise BookImportError(ImportErrorCode.INVALID_EPUB, "container.xml 中没有可用的 OPF 条目。")


def _text_of(el: etree._Element | None) -> str | None:
    if el is None or el.text is None:
        return None
    value = " ".join(el.itertext()).strip()
    return value or None


def _role_refinements(metadata: etree._Element) -> dict[str, str]:
    """EPUB3 refinements：`<meta refines="#creator" property="role">aut</meta>`。"""
    roles: dict[str, str] = {}
    for meta in metadata.findall(f"{{{OPF_NS}}}meta"):
        refines = (meta.get("refines") or "").lstrip("#")
        if refines and meta.get("property") == "role":
            value = (meta.text or "").strip().lower()
            if value:
                roles[refines] = value
    return roles


def _creator_refs(metadata: etree._Element | None) -> list[CreatorRef]:
    """解析 `dc:creator` 与角色（EPUB2 `opf:role` 或 EPUB3 refinements）。"""
    if metadata is None:
        return []
    refinements = _role_refinements(metadata)
    creators: list[CreatorRef] = []
    for el in metadata.findall(f"{{{DC_NS}}}creator"):
        name = _text_of(el)
        if not name:
            continue
        role = (el.get(f"{{{OPF_NS}}}role") or "").strip().lower() or None
        element_id = el.get("id")
        if role is None and element_id and element_id in refinements:
            role = refinements[element_id]
        creators.append(CreatorRef(name=name, role=role))
    return creators


def _cover_href_from_meta(metadata: etree._Element, manifest: dict[str, ManifestItem]) -> str | None:
    """EPUB2：`<meta name="cover" content="<item id>">` 指向封面图片。"""
    for meta in metadata.findall(f"{{{OPF_NS}}}meta"):
        if (meta.get("name") or "").lower() != "cover":
            continue
        item_id = meta.get("content") or ""
        item = manifest.get(item_id)
        if item is not None and item.media_type in COVER_MEDIA_TYPES:
            return item.href
    return None


def resolve_cover_href(
    metadata: etree._Element | None,
    manifest: dict[str, ManifestItem],
) -> str | None:
    """按 EPUB3 `properties=cover-image` → EPUB2 `<meta name=cover>` 顺序取封面图片。

    不接受 SVG：即使 `<img>` 不执行脚本，也不为封面引入 SVG 解析面（spec 7.2）。
    都不命中返回 None，前端用书名占位卡；不猜测、不把第一张图片当封面。
    """
    if metadata is None:
        return None
    for item in manifest.values():
        if "cover-image" in item.properties and item.media_type in COVER_MEDIA_TYPES:
            return item.href
    return _cover_href_from_meta(metadata, manifest)


def read_opf(read: ReadMember, opf_path: str) -> Structure:
    raw = read(opf_path)
    try:
        root = etree.fromstring(raw, parser=_SAFE_XML)
    except etree.XMLSyntaxError as exc:
        raise BookImportError(
            ImportErrorCode.INVALID_EPUB, "OPF 不是合法 XML。"
        ) from exc

    opf_dir = posixpath.dirname(opf_path)
    metadata = root.find(f".//{{{OPF_NS}}}metadata")
    title = _text_of(metadata.find(f"{{{DC_NS}}}title")) if metadata is not None else None
    creators = _creator_refs(metadata)
    language = (
        _text_of(metadata.find(f"{{{DC_NS}}}language")) if metadata is not None else None
    )
    rights = _text_of(metadata.find(f"{{{DC_NS}}}rights")) if metadata is not None else None
    source_note = (
        _text_of(metadata.find(f"{{{DC_NS}}}source")) if metadata is not None else None
    )

    manifest: dict[str, ManifestItem] = {}
    manifest_el = root.find(f".//{{{OPF_NS}}}manifest")
    if manifest_el is None:
        raise BookImportError(ImportErrorCode.INVALID_EPUB, "OPF 缺少 manifest。")
    for item in manifest_el.findall(f"{{{OPF_NS}}}item"):
        item_id = item.get("id")
        href = item.get("href")
        media_type = item.get("media-type") or ""
        if not item_id or not href:
            continue
        path, _ = normalize_href(opf_path, href)
        properties = tuple((item.get("properties") or "").split())
        manifest[item_id] = ManifestItem(item_id, path, media_type, properties)

    spine_el = root.find(f".//{{{OPF_NS}}}spine")
    if spine_el is None:
        raise BookImportError(ImportErrorCode.INVALID_EPUB, "OPF 缺少 spine。")
    spine: list[SpineItem] = []
    warnings: list[str] = []
    for itemref in spine_el.findall(f"{{{OPF_NS}}}itemref"):
        idref = itemref.get("idref")
        if not idref or idref not in manifest:
            raise BookImportError(
                ImportErrorCode.INVALID_EPUB,
                f"spine 引用了不存在的 manifest 条目：{idref}",
                {"idref": idref},
            )
        item = manifest[idref]
        linear = (itemref.get("linear") or "yes").lower() != "no"
        if not linear:
            continue
        if item.media_type and item.media_type != "application/xhtml+xml":
            warnings.append(f"spine 条目 {idref} media-type 为 {item.media_type}，已跳过。")
            continue
        if "nav" in item.properties:
            continue
        spine.append(SpineItem(href=item.href, linear=linear))
    if not spine:
        raise BookImportError(ImportErrorCode.INVALID_EPUB, "spine 中没有可阅读的 XHTML 单元。")

    nav_href = next(
        (m.href for m in manifest.values() if "nav" in m.properties), None
    )
    ncx_href = next(
        (m.href for m in manifest.values() if m.media_type == "application/x-dtbncx+xml"),
        None,
    )
    cover_href = resolve_cover_href(metadata, manifest)

    return Structure(
        opf_path=opf_path,
        opf_dir=opf_dir,
        title=title,
        creators=creators,
        language=language,
        rights=rights,
        source_note=source_note,
        manifest=manifest,
        spine=spine,
        nav_href=nav_href,
        ncx_href=ncx_href,
        cover_href=cover_href,
        warnings=warnings,
    )


def _toc_from_nav(read: ReadMember, nav_href: str) -> list[TocNode]:
    raw = read(nav_href)
    try:
        root = etree.fromstring(raw, parser=_SAFE_XML)
    except etree.XMLSyntaxError as exc:
        raise BookImportError(
            ImportErrorCode.INVALID_EPUB, "nav.xhtml 不是合法 XML。"
        ) from exc

    navs = root.findall(f".//{{{XHTML_NS}}}nav")
    toc_nav = None
    for nav in navs:
        ep_type = nav.get(f"{{{OPS_NS}}}type") or ""
        role = nav.get("role") or ""
        if "toc" in ep_type.split() or role == "doc-toc":
            toc_nav = nav
            break
    if toc_nav is None:
        return []

    order = 0

    def assign_orders(nodes: list[TocNode]) -> None:
        """先序编号：分组节点先于其子节点；保证全树 order 严格递增。"""
        nonlocal order
        for node in nodes:
            node.order = order
            order += 1
            assign_orders(node.children)

    def parse_ol(ol: etree._Element) -> list[TocNode]:
        nodes: list[TocNode] = []
        for li in ol.findall(f"{{{XHTML_NS}}}li"):
            anchor = li.find(f"{{{XHTML_NS}}}a")
            label_el = anchor if anchor is not None else li.find(f"{{{XHTML_NS}}}span")
            title = _text_of(label_el) or ""
            href = anchor.get("href") if anchor is not None else None
            fragment = None
            if href:
                href, fragment = normalize_href(nav_href, href)
            child_ol = li.find(f"{{{XHTML_NS}}}ol")
            children = parse_ol(child_ol) if child_ol is not None else []
            nodes.append(
                TocNode(title=title, href=href, fragment=fragment, order=0, children=children)
            )
        return nodes

    ol = toc_nav.find(f"{{{XHTML_NS}}}ol")
    nodes = parse_ol(ol) if ol is not None else []
    assign_orders(nodes)
    return nodes


def _toc_from_ncx(read: ReadMember, ncx_href: str) -> list[TocNode]:
    raw = read(ncx_href)
    try:
        root = etree.fromstring(raw, parser=_SAFE_XML)
    except etree.XMLSyntaxError as exc:
        raise BookImportError(
            ImportErrorCode.INVALID_EPUB, f"NCX 不是合法 XML：{ncx_href}"
        ) from exc

    def local(el: etree._Element, name: str) -> list[etree._Element]:
        return el.xpath(f"./*[local-name()='{name}']")

    order = 0

    def parse_point(point: etree._Element) -> TocNode:
        label = point.xpath("./*[local-name()='navLabel']/*[local-name()='text']")
        title = " ".join(label[0].itertext()).strip() if label else ""
        content = point.xpath("./*[local-name()='content']")
        src = content[0].get("src") if content else None
        href = fragment = None
        if src:
            href, fragment = normalize_href(ncx_href, src)
        children = [parse_point(child) for child in point.xpath("./*[local-name()='navPoint']")]
        return TocNode(title=title, href=href, fragment=fragment, order=0, children=children)

    def assign_orders(nodes: list[TocNode]) -> None:
        nonlocal order
        for node in nodes:
            node.order = order
            order += 1
            assign_orders(node.children)

    nav_map = root.xpath(".//*[local-name()='navMap']")
    if not nav_map:
        return []
    nodes = [parse_point(point) for point in local(nav_map[0], "navPoint")]
    assign_orders(nodes)
    return nodes


def toc_from_spine(structure: Structure) -> list[TocNode]:
    """无 Nav/NCX 时的降级：每个正文单元一个节点，标题用文件名（后续可用首个标题覆盖）。"""
    nodes = []
    for index, href in enumerate(structure.content_hrefs()):
        title = posixpath.splitext(posixpath.basename(href))[0]
        nodes.append(TocNode(title=title, href=href, fragment=None, order=index))
    return nodes


def read_toc(
    read: ReadMember, structure: Structure
) -> tuple[list[TocNode], Literal["nav", "ncx", "spine"], list[str]]:
    """优先 Nav、其次 NCX（二者皆是 EPUB 目录、不依赖 manifest 声明），最后用 Spine 生成。

    返回 (目录树, 来源, warnings)。缺 NCX 是合法输入：只有在 Nav/NCX 都不可用时才降级。
    """
    warnings: list[str] = []
    if structure.nav_href:
        try:
            nodes = _toc_from_nav(read, structure.nav_href)
            if nodes:
                return nodes, "nav", warnings
            warnings.append("nav 中没有 toc 目录，回退到 NCX。")
        except BookImportError as exc:
            warnings.append(f"nav 解析失败，回退到 NCX：{exc.message}")

    # 不依赖 manifest 里的 NCX 声明：按惯例探测 EPUB/toc.ncx，
    # 缺失说明该书没有 NCX（不是错误），存在则作为目录来源。
    ncx_candidates = [structure.ncx_href] if structure.ncx_href else []
    conventional = posixpath.join(structure.opf_dir, "toc.ncx")
    if conventional not in ncx_candidates:
        ncx_candidates.append(conventional)
    for candidate in ncx_candidates:
        try:
            nodes = _toc_from_ncx(read, candidate)
        except BookImportError:
            continue
        if nodes:
            return nodes, "ncx", warnings
        warnings.append(f"{candidate} 中没有 navPoint。")

    warnings.append("没有可用的 Nav/NCX 目录，已按 Spine 生成目录。")
    return toc_from_spine(structure), "spine", warnings


def flatten_toc(nodes: list[TocNode]) -> list[TocNode]:
    flat: list[TocNode] = []

    def walk(items: list[TocNode]) -> None:
        for node in items:
            flat.append(node)
            walk(node.children)

    walk(nodes)
    return flat


def toc_titles_by_href(toc: list[TocNode]) -> dict[str, tuple[str, int]]:
    """先序遍历中第一个指向某 href 的节点决定 Section 标题与 toc_order。"""
    mapping: dict[str, tuple[str, int]] = {}
    for node in flatten_toc(toc):
        if node.href and node.href not in mapping and node.title:
            mapping[node.href] = (node.title, node.order)
    return mapping


def unmatched_toc_hrefs(toc: list[TocNode], structure: Structure) -> list[str]:
    content = set(structure.content_hrefs())
    return [node.href for node in flatten_toc(toc) if node.href and node.href not in content]
