import type { Block, DocumentDetail, DocumentSummary, Note, TocNode, Work } from "../api/types";

export function makeBlock(
  id: string,
  text: string,
  extra: Partial<Block> = {},
): Block {
  return {
    id,
    document_id: "doc1",
    section_id: "s1",
    section_path: ["第一章"],
    section_path_source: "toc",
    reading_order: 0,
    block_type: "paragraph",
    source_role: "primary_text",
    text,
    source_locator: {},
    links: [],
    ...extra,
  };
}

export function makeDocument(extra: Partial<DocumentDetail> = {}): DocumentDetail {
  return {
    id: "doc1",
    work_id: "work1",
    work_title: "理想国",
    author_key: "plato",
    author_name: "柏拉图",
    edition_id: "ed1",
    translator: null,
    file_format: "epub",
    parser_version: "epub-m2/1",
    status: "ready",
    cover_url: "/api/v1/documents/doc1/cover",
    quality: {
      block_count: 3,
      section_count: 2,
      author_resolution: "ok",
      note_role_resolution: "ok",
      index_status: "pending",
      exact_index_status: "pending",
      warning_count: 0,
    },
    created_at: "2026-12-13T00:00:00Z",
    updated_at: "2026-12-13T00:00:00Z",
    file_hash: "sha256:abc",
    conversion_chain: null,
    quality_report: {
      section_count: 2,
      block_count: 3,
      empty_sections: [],
      duplicate_blocks: [],
      unmatched_toc_items: [],
      orphan_notes: [],
      unhandled_html_tags: {},
      image_count: 0,
      table_count: 0,
      author_resolution: "ok",
      note_role_resolution: "ok",
      index_status: "pending",
      exact_index_status: "pending",
      warnings: [],
    },
    toc_source: "nav",
    ...extra,
  };
}

export function makeWork(extra: Partial<Work> = {}): Work {
  return {
    id: "work1",
    title: "理想国",
    author: "柏拉图",
    author_id: "aut1",
    author_key: "plato",
    author_status: "resolved",
    language: "en",
    document_count: 1,
    document_ids: ["doc1"],
    ...extra,
  };
}

export function makeToc(): TocNode[] {
  return [
    { title: "第一章", href: "c1.xhtml", fragment: null, order: 0, section_id: "s1", children: [] },
    {
      title: "第二编",
      href: null,
      fragment: null,
      order: 1,
      section_id: null,
      children: [
        {
          title: "第二章",
          href: "c2.xhtml",
          fragment: null,
          order: 2,
          section_id: "s2",
          children: [],
        },
      ],
    },
  ];
}

export function makeNote(extra: Partial<Note> = {}): Note {
  return {
    id: "n1",
    document_id: "doc1",
    work_id: "work1",
    block_id: "b1",
    selection_start: 0,
    selection_end: 4,
    note_type: "excerpt",
    origin: "user",
    body_md: "> 第一段文字",
    source_run_id: null,
    source_span_ids: [],
    status: "active",
    revision: 1,
    created_at: "2026-12-13T01:00:00Z",
    updated_at: "2026-12-13T01:00:00Z",
    ...extra,
  };
}

export type { DocumentSummary };
