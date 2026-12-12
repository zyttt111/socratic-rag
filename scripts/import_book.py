"""解析 EPUB 并打印结构摘要（M1 验收入口；不写数据库）。

用法：
    uv run python scripts/import_book.py <file.epub> --dry-run
    uv run python scripts/import_book.py <file.epub> --dry-run --json

`--dry-run` 是当前唯一模式：M3 接入 Import API 后，默认行为会变为写库，
dry-run 则保留为"只看解析结果、不改数据"的安全入口。
"""

import argparse
import json
import sys
from pathlib import Path

from app.importers.base import BookImportError
from app.importers.epub_importer import EpubImporter


def _summary(book) -> None:  # noqa: ANN001 - ParsedBook
    print(f"document: {book.document_id}  hash: {book.file_hash[:16]}…")
    print(f"title: {book.title}")
    if book.author:
        print(f"author: {book.author.name}  key: {book.author_key}  source: {book.author.source}")
        if book.contributors:
            print(f"contributors: {'; '.join(book.contributors)}")
    print(f"language: {book.language or '-'}   toc_source: {book.toc_source}")
    print(f"parser_version: {book.parser_version}")
    print(f"sections: {len(book.sections)}  blocks: {len(book.blocks)}  links: {len(book.links)}")
    print("\n目录（缩进表示层级）：")
    for node in book.toc:
        print(f"  {node.order:>3}  {node.title}  {node.href or '(分组)'}")
        for child in node.children:
            print(f"       └─ {child.order:>3}  {child.title}  {child.href or '(分组)'}")
    print("\n阅读顺序（Spine）：")
    for section in book.sections:
        count = sum(1 for b in book.blocks if b.section_id == section.id)
        print(f"  {section.reading_order:>3}  {section.title:<40} {count:>3} blocks  {section.source_href}")
    print("\n质量报告：")
    print(json.dumps(book.quality.model_dump(), ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, help="EPUB 文件路径")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="只解析并打印，不写库（当前也是唯一可用模式）",
    )
    parser.add_argument("--json", action="store_true", help="输出完整 ParsedBook JSON")
    args = parser.parse_args(argv)

    if not args.path.exists():
        print(f"文件不存在：{args.path}", file=sys.stderr)
        return 2

    try:
        book = EpubImporter().parse(args.path)
    except BookImportError as exc:
        print(f"导入失败 [{exc.code}] {exc.message}", file=sys.stderr)
        if exc.details:
            print(json.dumps(exc.details, ensure_ascii=False), file=sys.stderr)
        return 1

    if args.json:
        print(book.model_dump_json(indent=2))
    else:
        _summary(book)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
