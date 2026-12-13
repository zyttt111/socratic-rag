/** 书库封面网格（M4）：作者分区 + 每个 Edition/Document 一张卡片。 */

import type { DocumentSummary, Work } from "../../api/types";

/** 同一个文件（同一 Document）只属于一张卡片；不同译本/版本各自一张。 */
export interface ShelfItem {
  document: DocumentSummary;
  work: Work;
}

export interface ShelfGroup {
  author: string;
  items: ShelfItem[];
}

/** 跨作者分组：作者名作分区标题，分区内按书名排序（封面属于 Edition，卡片以 Document 为单位）。 */
export function groupShelfItems(
  works: Work[],
  documentsById: Map<string, DocumentSummary>,
): ShelfGroup[] {
  const groups = new Map<string, ShelfItem[]>();
  for (const work of works) {
    const items: ShelfItem[] = [];
    for (const documentId of work.document_ids) {
      const document = documentsById.get(documentId);
      if (document) {
        items.push({ document, work });
      }
    }
    if (items.length === 0) {
      continue;
    }
    const author = work.author ?? "未知作者";
    const group = groups.get(author) ?? [];
    group.push(...items);
    groups.set(author, group);
  }
  return [...groups.entries()]
    .map(([author, items]) => ({
      author,
      items: [...items].sort((a, b) => a.work.title.localeCompare(b.work.title, "zh")),
    }))
    .sort((a, b) => a.author.localeCompare(b.author, "zh"));
}

/** 无封面占位色：按书名稳定取色，刷新前后一致。 */
export const PLACEHOLDER_TINTS = ["#7a5a3a", "#3e5f6d", "#5d4a6b", "#4f6247", "#6b4f2a"];

export function firstGlyph(title: string): string {
  return Array.from(title.trim())[0] ?? "书";
}

export function tintFor(seed: string): string {
  let hash = 0;
  for (const char of seed) {
    hash = (hash * 31 + char.codePointAt(0)!) % 9973;
  }
  return PLACEHOLDER_TINTS[hash % PLACEHOLDER_TINTS.length];
}
