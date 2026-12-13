"""EPUB Importer 门面（DEVELOPMENT_SPEC 第 7.2 节）。

`EpubImporter.parse()` 是 Gate A 的唯一解析入口：
文件安全（`epub.py`）→ OPF/Spine/TOC（`structure.py`）→ Block/链接（`index_plan.py`）
→ 质量报告（`quality.py`）。无副作用，不写数据库。

实现顺序说明：先解析全部 Spine 单元并建立 (href, element_id) → block_id 映射，
再统一解析链接，这样正文里的 noteref 可以挂到 Notes 单元里后出现的 Block。
"""

import zipfile
from dataclasses import dataclass
from pathlib import Path

from app.config import Settings, get_settings
from app.domain.enums import ImportErrorCode
from app.importers import index_plan
from app.importers.base import (
    NORMALIZER_VERSION,
    BookImportError,
    ImportQualityReport,
    ParsedBook,
    ParsedSection,
    TocNode,
    document_id_from_hash,
    normalize_text,
    resolve_author_ref,
    section_id_for,
)
from app.importers.epub import file_sha256, inspect_zip, sniff_format
from app.importers.quality import build_report
from app.importers.structure import (
    EpubZipReader,
    Structure,
    read_container,
    read_opf,
    read_toc,
    toc_titles_by_href,
    unmatched_toc_hrefs,
)

PARSER_VERSION = f"epub-m2/1;{NORMALIZER_VERSION}"


@dataclass
class _UnitPass:
    sections: list[ParsedSection]
    blocks: list
    anchors: list[index_plan.RawAnchor]
    blocks_by_fragment: dict[tuple[str, str], str]
    block_counts: dict[str, int]
    quality: ImportQualityReport


def _collect_units(
    read: EpubZipReader,
    structure: Structure,
    document_id: str,
    toc: list[TocNode],
    use_toc_titles: bool,
    collect_duplicates: bool,
    duplicate_hashes: set[str] | None = None,
) -> _UnitPass:
    """按 Spine 顺序提取每个单元的 Block，返回链接解析所需的中间数据。

    `collect_duplicates=False` 用于文档级重复预扫描：只登记哈希、不写质量报告，
    避免同一重复在预扫描与正式解析中被报告两次。
    """
    titles = toc_titles_by_href(toc) if use_toc_titles else {}
    sections: list[ParsedSection] = []
    blocks: list = []
    anchors: list[index_plan.RawAnchor] = []
    blocks_by_fragment: dict[tuple[str, str], str] = {}
    block_counts: dict[str, int] = {}
    quality = ImportQualityReport()
    reading_order = 0
    image_count = 0
    table_count = 0
    seen = duplicate_hashes if duplicate_hashes is not None else set()

    for index, href in enumerate(structure.content_hrefs()):
        title, toc_order = titles.get(href, (None, None))
        section_id = section_id_for(document_id, href)
        section = ParsedSection(
            id=section_id,
            parent_id=None,
            title=title or Path(href).stem,
            reading_order=index,
            source_href=href,
            toc_order=toc_order,
        )
        sections.append(section)
        extraction = index_plan.extract_blocks(
            read(href),
            unit_href=href,
            document_id=document_id,
            section_id=section_id,
            reading_order_start=reading_order,
            quality=quality,
            duplicate_hashes=seen,
            collect_duplicates=collect_duplicates,
        )
        if not title and extraction.first_heading:
            section.title = extraction.first_heading
        reading_order += len(extraction.blocks)
        block_counts[section_id] = len(extraction.blocks)
        blocks.extend(extraction.blocks)
        anchors.extend(extraction.anchors)
        for element_id, block_id in extraction.element_ids:
            blocks_by_fragment.setdefault((href, element_id), block_id)
        image_count += extraction.image_count
        table_count += extraction.table_count
        quality.has_footnotes = quality.has_footnotes or extraction.has_footnotes
        quality.has_endnotes = quality.has_endnotes or extraction.has_endnotes
        quality.unknown_note_blocks += extraction.unknown_notes

    quality.image_count = image_count
    quality.table_count = table_count
    return _UnitPass(
        sections=sections,
        blocks=blocks,
        anchors=anchors,
        blocks_by_fragment=blocks_by_fragment,
        block_counts=block_counts,
        quality=quality,
    )

class EpubImporter:
    """`BookImporter` 的 EPUB 实现。实例可复用；`parse()` 只读输入文件。"""

    def __init__(self, settings: Settings | None = None):
        self._settings = settings or get_settings()

    def supports(self, path: Path) -> bool:
        return path.exists() and sniff_format(path) == "epub"

    def parse(self, path: Path, document_id: str | None = None) -> ParsedBook:
        fmt = sniff_format(path)
        if fmt not in ("epub", "zip_unknown"):
            raise BookImportError(
                ImportErrorCode.UNSUPPORTED_FORMAT,
                f"不支持的格式：{fmt}（M1 只解析 EPUB）。",
                {"format": fmt},
            )

        settings = self._settings
        file_hash = file_sha256(path)
        inspect_zip(path, settings.epub_max_entries, settings.epub_max_extracted_bytes)
        doc_id = document_id or document_id_from_hash(file_hash)

        with zipfile.ZipFile(path) as zf:
            read = EpubZipReader(zf)
            structure = read_opf(read, read_container(read))
            toc, toc_source, toc_warnings = read_toc(read, structure)
            use_toc_titles = toc_source != "spine"

            # 单遍解析：共享哈希集合，跨单元检测重复；脚注类型与 source_role 同遍产出。
            pass_ = _collect_units(
                read, structure, doc_id, toc,
                use_toc_titles=use_toc_titles,
                collect_duplicates=True,
            )
            quality = pass_.quality
            duplicates = quality.duplicate_entries
            note_resolution = "unknown" if quality.unknown_note_blocks else "ok"

            unit_hrefs = {s.source_href for s in pass_.sections if s.source_href}
            notes_hrefs = index_plan.notes_like_units(sorted(unit_hrefs))
            links = index_plan.resolve_links(
                pass_.anchors, unit_hrefs, pass_.blocks_by_fragment, notes_hrefs,
                quality=quality,
            )

        title = normalize_text(structure.title or "") or Path(path).stem
        author, author_resolution, contributors = resolve_author_ref(
            structure.creators, title
        )

        report = build_report(
            sections=pass_.sections,
            blocks=pass_.blocks,
            block_counts_by_section=pass_.block_counts,
            duplicate_blocks=duplicates,
            unmatched_toc_items=unmatched_toc_hrefs(toc, structure),
            orphan_notes=quality.orphan_notes,
            unhandled_html_tags=quality.unhandled_html_tags,
            image_count=quality.image_count,
            table_count=quality.table_count,
            author_resolution=author_resolution,
            note_role_resolution=note_resolution,
            warnings=quality.warnings,
        )
        if toc_warnings:
            report.warnings.extend(w for w in toc_warnings if w not in report.warnings)
        report.warnings.extend(
            w for w in structure.warnings if w not in report.warnings
        )
        if author_resolution == "fallback":
            warning = "EPUB 未提供作者信息，已按书名派生占位作者键。"
            if warning not in report.warnings:
                report.warnings.append(warning)
        if note_resolution == "unknown":
            warning = "部分注释未声明 epub:type，已按脚注归并（note_role_resolution=unknown）。"
            if warning not in report.warnings:
                report.warnings.append(warning)

        if not pass_.blocks:
            raise BookImportError(ImportErrorCode.EMPTY_DOCUMENT, "EPUB 解析完成但没有有效 Block。")

        return ParsedBook(
            document_id=doc_id,
            file_hash=file_hash,
            parser_version=PARSER_VERSION,
            title=title,
            author=author,
            author_key=author.key,
            contributors=contributors,
            language=structure.language,
            rights=structure.rights,
            source_note=structure.source_note,
            cover_href=structure.cover_href,
            toc=toc,
            toc_source=toc_source,
            sections=pass_.sections,
            blocks=pass_.blocks,
            links=links,
            stats=report.model_dump(
                include={"section_count", "block_count", "image_count", "table_count"}
            ),
            quality=report,
            warnings=report.warnings,
        )
