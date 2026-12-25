/** 前端类型与后端响应字段的防漂移检查（编译期一侧）。

 * 每个常量的类型是 `Record<keyof T, true>`：TS 类型缺字段或多字段都会在这里编译失败。
 * payloadKeys.test.ts 再把这些键与 payloads.snapshot.json（由后端真实响应录得）逐项比对。
 */

import type {
  AnchorCandidate,
  Author,
  Block,
  BookScope,
  Capabilities,
  Concept,
  ConceptMention,
  ContextResolution,
  DeleteDocumentResult,
  DocumentDetail,
  DocumentSummary,
  EvidenceGroup,
  EvidenceItem,
  EvidencePacket,
  ExactSearchResult,
  Health,
  ImportJob,
  Memory,
  MemoryProposal,
  JobStatusResult,
  NeighborBlock,
  NeighborNote,
  NeighborResult,
  Note,
  QualityReport,
  QualitySummary,
  ReadingAnchor,
  ReadingPosition,
  ReindexResult,
  SearchHit,
  SectionBlocks,
  SpanView,
  StudyMessage,
  StudyRun,
  StudyRunCreated,
  StudySession,
  StudyTrace,
  DataSending,
  SettingsView,
  TocNode,
  UploadResult,
  Work,
} from "./types";

const health: Record<keyof Health, true> = {
  status: true,
  database: true,
  migrations: true,
  data_dir_writable: true,
  frontend_built: true,
  sqlite_version: true,
};

const capabilities: Record<keyof Capabilities, true> = {
  epub: true,
  mobi: true,
  calibre_path_configured: true,
  embedding: true,
  embedding_model: true,
  embedding_dim: true,
  semantic_index_status: true,
  llm: true,
  vector_index: true,
  exact_index: true,
};

const work: Record<keyof Work, true> = {
  id: true,
  title: true,
  author: true,
  author_id: true,
  author_key: true,
  author_status: true,
  language: true,
  document_count: true,
  document_ids: true,
};

const author: Record<keyof Author, true> = {
  id: true,
  canonical_name: true,
  aliases: true,
  status: true,
  work_count: true,
  document_count: true,
};

const document: Record<keyof DocumentSummary, true> = {
  id: true,
  work_id: true,
  work_title: true,
  author_key: true,
  author_name: true,
  edition_id: true,
  translator: true,
  file_format: true,
  parser_version: true,
  status: true,
  cover_url: true,
  quality: true,
  created_at: true,
  updated_at: true,
};

const documentDetail: Record<keyof DocumentDetail, true> = {
  ...document,
  file_hash: true,
  conversion_chain: true,
  quality_report: true,
  toc_source: true,
};

const quality: Record<keyof QualitySummary, true> = {
  block_count: true,
  section_count: true,
  author_resolution: true,
  note_role_resolution: true,
  index_status: true,
  exact_index_status: true,
  warning_count: true,
};

const qualityReport: Record<keyof QualityReport, true> = {
  section_count: true,
  block_count: true,
  empty_sections: true,
  duplicate_blocks: true,
  unmatched_toc_items: true,
  orphan_notes: true,
  unhandled_html_tags: true,
  image_count: true,
  table_count: true,
  author_resolution: true,
  note_role_resolution: true,
  index_status: true,
  exact_index_status: true,
  warnings: true,
};

const tocNode: Record<keyof TocNode, true> = {
  title: true,
  href: true,
  fragment: true,
  order: true,
  section_id: true,
  children: true,
};

const block: Record<keyof Block, true> = {
  id: true,
  document_id: true,
  section_id: true,
  section_path: true,
  section_path_source: true,
  reading_order: true,
  block_type: true,
  source_role: true,
  text: true,
  source_locator: true,
  links: true,
};

const sectionBlocks: Record<keyof SectionBlocks, true> = {
  document_id: true,
  section_id: true,
  section_title: true,
  items: true,
  next_cursor: true,
};

const position: Record<keyof ReadingPosition, true> = {
  document_id: true,
  section_id: true,
  block_id: true,
  selection_start: true,
  selection_end: true,
  pinned: true,
  updated_at: true,
  block_text: true,
};

const importJob: Record<keyof ImportJob, true> = {
  job_id: true,
  document_id: true,
  status: true,
  stage: true,
  progress: true,
  error_code: true,
  error_message: true,
  log_id: true,
  duplicate: true,
  quality: true,
  warnings: true,
  created_at: true,
  updated_at: true,
};

const uploadResult: Record<keyof UploadResult, true> = {
  job_id: true,
  document_id: true,
  status: true,
  duplicate: true,
  message: true,
};

const jobStatus: Record<keyof JobStatusResult, true> = {
  job_id: true,
  document_id: true,
  status: true,
  stage: true,
  progress: true,
  error_code: true,
};

const deleteDocumentResult: Record<keyof DeleteDocumentResult, true> = {
  document_id: true,
  deleted: true,
  source_deleted: true,
  partial: true,
  warnings: true,
  already_deleted: true,
  log_id: true,
};

const note: Record<keyof Note, true> = {
  id: true,
  document_id: true,
  work_id: true,
  block_id: true,
  selection_start: true,
  selection_end: true,
  note_type: true,
  origin: true,
  body_md: true,
  source_run_id: true,
  source_span_ids: true,
  status: true,
  revision: true,
  created_at: true,
  updated_at: true,
};

const searchHit: Record<keyof SearchHit, true> = {
  block_id: true,
  span_id: true,
  document_id: true,
  author_key: true,
  section_path: true,
  section_path_source: true,
  block_type: true,
  source_role: true,
  match_start: true,
  match_end: true,
  exact_text: true,
  exact_rank: true,
  semantic_rank: true,
  combined_score: true,
  matched_terms: true,
};

const exactSearchResult: Record<keyof ExactSearchResult, true> = {
  ok: true,
  query: true,
  items: true,
  partial_index: true,
  skipped_document_ids: true,
  notes: true,
};

const reindexResult: Record<keyof ReindexResult, true> = {
  document_id: true,
  status: true,
  row_count: true,
  tokenizer: true,
  rebuilt_at: true,
  semantic_index_status: true,
  semantic_row_count: true,
};

const bookScope: Record<keyof BookScope, true> = {
  document_ids: true,
  work_ids: true,
  author_keys: true,
  section_id: true,
  source_roles: true,
};

const spanView: Record<keyof SpanView, true> = {
  span_id: true,
  block_id: true,
  document_id: true,
  start: true,
  end: true,
  exact_text: true,
  quote_hash: true,
  source_role: true,
  section_id: true,
  section_path: true,
  section_path_source: true,
  source_locator: true,
  integrity_ok: true,
};

const neighborBlock: Record<keyof NeighborBlock, true> = {
  block_id: true,
  reading_order: true,
  block_type: true,
  source_role: true,
  text: true,
  is_anchor: true,
  span_ids: true,
};

const neighborNote: Record<keyof NeighborNote, true> = {
  note_id: true,
  block_id: true,
  note_type: true,
  origin: true,
  status: true,
  body_md: true,
  selection_start: true,
  selection_end: true,
};

const neighborResult: Record<keyof NeighborResult, true> = {
  ok: true,
  document_id: true,
  section_id: true,
  section_path: true,
  section_path_source: true,
  anchor_block_id: true,
  blocks: true,
  notes: true,
  truncated: true,
  has_more_before: true,
  has_more_after: true,
  messages: true,
};

const readingAnchor: Record<keyof ReadingAnchor, true> = {
  work_id: true,
  edition_id: true,
  document_id: true,
  section_id: true,
  block_id: true,
  selection_start: true,
  selection_end: true,
};

const anchorCandidate: Record<keyof AnchorCandidate, true> = {
  work_id: true,
  work_title: true,
  document_id: true,
  section_id: true,
  block_id: true,
  section_path: true,
};

const contextResolution: Record<keyof ContextResolution, true> = {
  ok: true,
  resolved_anchor: true,
  resolved_scope: true,
  candidates: true,
  missing: true,
};

const conceptMention: Record<keyof ConceptMention, true> = {
  block_id: true,
  document_id: true,
  author_key: true,
  section_path: true,
  match_start: true,
  match_end: true,
  exact_text: true,
  matched_term: true,
  mention_kind: true,
  verification_status: true,
};

const evidenceItem: Record<keyof EvidenceItem, true> = {
  span_id: true,
  document_id: true,
  author_key: true,
  work_title: true,
  section_path: true,
  block_id: true,
  start: true,
  end: true,
  exact_text: true,
  source_role: true,
};

const evidenceGroup: Record<keyof EvidenceGroup, true> = {
  author_key: true,
  author_name: true,
  work_ids: true,
  items: true,
  coverage: true,
};

const evidencePacket: Record<keyof EvidencePacket, true> = {
  anchor: true,
  scope: true,
  groups: true,
  section_context: true,
  retrieval_notes: true,
  missing_authors: true,
  truncated: true,
};

const studySession: Record<keyof StudySession, true> = {
  id: true,
  mode: true,
  anchor: true,
  scope: true,
  requested_authors: true,
  active_run_id: true,
  message_count: true,
  created_at: true,
  updated_at: true,
};

const studyMessage: Record<keyof StudyMessage, true> = {
  id: true,
  session_id: true,
  run_id: true,
  ordinal: true,
  role: true,
  content: true,
  anchor: true,
  citations: true,
  origin: true,
  created_at: true,
};

const studyRun: Record<keyof StudyRun, true> = {
  id: true,
  session_id: true,
  status: true,
  request: true,
  model_name: true,
  prompt_version: true,
  started_at: true,
  ended_at: true,
  error_code: true,
  final_payload: true,
  interrupt: true,
  events_url: true,
  created_at: true,
  updated_at: true,
};

const studyRunCreated: Record<keyof StudyRunCreated, true> = {
  run_id: true,
  session_id: true,
  status: true,
  events_url: true,
};

const memory: Record<keyof Memory, true> = {
  id: true,
  memory_type: true,
  status: true,
  payload: true,
  evidence: true,
  scope_work_id: true,
  scope_document_id: true,
  source_note_id: true,
  source_proposal_id: true,
  supersedes_id: true,
  superseded_by: true,
  created_at: true,
  updated_at: true,
};

const memoryProposal: Record<keyof MemoryProposal, true> = {
  id: true,
  run_id: true,
  memory_type: true,
  payload: true,
  evidence: true,
  status: true,
  scope_work_id: true,
  scope_document_id: true,
  source_note_id: true,
  decided_at: true,
  created_at: true,
};

const concept: Record<keyof Concept, true> = {
  id: true,
  work_id: true,
  canonical_name: true,
  aliases: true,
  status: true,
  cards: true,
  open_questions: true,
  mentions: true,
};

const settings: Record<keyof SettingsView, true> = {
  app_host: true,
  app_port: true,
  app_data_dir: true,
  app_log_level: true,
  calibre_configured: true,
  calibre_converter_path: true,
  model_provider: true,
  model_name: true,
  model_base_url: true,
  model_api_key_configured: true,
  embedding_provider: true,
  embedding_model: true,
  embedding_base_url: true,
  embedding_api_key_configured: true,
  embedding_dim: true,
  embedding_batch_size: true,
  agent_max_steps: true,
  agent_max_tool_failures: true,
  retrieval_limit: true,
  retrieval_rrf_k: true,
  study_graph_enabled: true,
  data_sending_mode: true,
  data_sending: true,
};

const dataSending: Record<keyof DataSending, true> = {
  book_parsing: true,
  index_storage: true,
  llm: true,
  embedding: true,
  memory_and_export: true,
};

const studyTrace: Record<keyof StudyTrace, true> = {
  run_id: true,
  events: true,
  graph_events: true,
};

const lists = {
  health,
  capabilities,
  work,
  author,
  document,
  documentDetail,
  quality,
  qualityReport,
  tocNode,
  block,
  sectionBlocks,
  position,
  importJob,
  uploadResult,
  jobStatus,
  deleteDocumentResult,
  note,
  searchHit,
  exactSearchResult,
  reindexResult,
  bookScope,
  spanView,
  neighborBlock,
  neighborNote,
  neighborResult,
  readingAnchor,
  anchorCandidate,
  contextResolution,
  conceptMention,
  evidenceItem,
  evidenceGroup,
  evidencePacket,
  studySession,
  studyMessage,
  studyRun,
  studyRunCreated,
  memory,
  memoryProposal,
  concept,
  settings,
  dataSending,
  studyTrace,
};

export const payloadKeys: Record<string, string[]> = Object.fromEntries(
  Object.entries(lists).map(([name, value]) => [name, Object.keys(value).sort()]),
);
