"""解析质量报告组装（DEVELOPMENT_SPEC 第 7.4 节，v1.1）。

所有数值来自真实解析结果；没有对应统计时保持 0 / 空列表，不用占位数字。
M1 的 `index_status` 恒为 `pending`（FTS/向量属于 M6/M7）。

M2 起：
- `stats` 不再单独维护，统一从本报告派生；
- `author_resolution` 与 `note_role_resolution` 由解析过程产生，不在这里猜测。
"""

from typing import Literal

from app.importers.base import (
    ImportQualityReport,
    ParsedBlock,
    ParsedSection,
)


def merge_unhandled(target: dict[str, int], extra: dict[str, int]) -> None:
    for tag, count in extra.items():
        target[tag] = target.get(tag, 0) + count


def build_report(
    *,
    sections: list[ParsedSection],
    blocks: list[ParsedBlock],
    block_counts_by_section: dict[str, int],
    duplicate_blocks: list[str],
    unmatched_toc_items: list[str],
    orphan_notes: list[str],
    unhandled_html_tags: dict[str, int],
    image_count: int,
    table_count: int,
    author_resolution: Literal["ok", "missing", "fallback"] = "ok",
    note_role_resolution: Literal["ok", "unknown"] = "ok",
    warnings: list[str],
) -> ImportQualityReport:
    empty_sections = [s.id for s in sections if block_counts_by_section.get(s.id, 0) == 0]
    return ImportQualityReport(
        section_count=len(sections),
        block_count=len(blocks),
        empty_sections=empty_sections,
        duplicate_blocks=list(duplicate_blocks),
        unmatched_toc_items=list(unmatched_toc_items),
        orphan_notes=list(orphan_notes),
        unhandled_html_tags=dict(unhandled_html_tags),
        image_count=image_count,
        table_count=table_count,
        author_resolution=author_resolution,
        note_role_resolution=note_role_resolution,
        index_status="pending",
        warnings=list(warnings),
    )
