/** 后端响应类型（DEVELOPMENT_SPEC 14.2–14.4、14.8）。

 * 字段与 app/api/deps.py、app/services/notes.py 的实际返回一一对应；
 * payload-keys.json 加 test_frontend_contract.py 防止两边漂移。
 */

export interface Health {
  status: string;
  database: string;
  migrations: string;
  data_dir_writable: boolean;
  frontend_built: boolean;
  sqlite_version: string;
}

export interface Capabilities {
  epub: boolean;
  mobi: boolean;
  calibre_path_configured: boolean;
  embedding: boolean;
  /** M7：当前 Embedding 模型与维度；未配置时仍给出配置默认值。 */
  embedding_model: string | null;
  embedding_dim: number;
  semantic_index_status: string;
  llm: boolean;
  vector_index: string;
  exact_index: string;
}

export interface Work {
  id: string;
  title: string;
  author: string | null;
  author_id: string | null;
  author_key: string | null;
  author_status: string | null;
  language: string | null;
  document_count: number;
  document_ids: string[];
}

export interface Author {
  id: string;
  canonical_name: string;
  aliases: string[];
  status: string;
  work_count: number;
  document_count: number;
}

export interface QualitySummary {
  block_count: number;
  section_count: number;
  author_resolution: string | null;
  note_role_resolution: string | null;
  index_status: string;
  /** M6：精确索引的真实状态；index_status 是 M7 前的兼容别名（spec 7.4、A.6 D12）。 */
  exact_index_status: string;
  warning_count: number;
}

export interface DocumentSummary {
  id: string;
  work_id: string | null;
  work_title: string | null;
  author_key: string | null;
  author_name: string | null;
  edition_id: string | null;
  translator: string | null;
  file_format: string;
  parser_version: string;
  status: string;
  /** 封面派生的 API 路径；无封面为 null，前端用书名占位卡（spec 7.2）。 */
  cover_url: string | null;
  quality: QualitySummary;
  created_at: string | null;
  updated_at: string | null;
}

export interface QualityReport {
  section_count: number;
  block_count: number;
  empty_sections: string[];
  duplicate_blocks: string[];
  unmatched_toc_items: string[];
  orphan_notes: string[];
  unhandled_html_tags: Record<string, number>;
  image_count: number;
  table_count: number;
  author_resolution: string;
  note_role_resolution: string;
  index_status: string;
  /** M6：精确索引的真实状态；index_status 是 M7 前的兼容别名（spec 7.4、A.6 D12）。 */
  exact_index_status: string;
  warnings: string[];
}

/** M16：MOBI→EPUB 转换链（spec 7.5 / 附录 A.18 D104）；EPUB 文档为 null。 */
export interface ConversionChain {
  converter: string;
  converter_version: string | null;
  chain: { from: string; to: string }[];
  warnings: string[];
}

export interface DocumentDetail extends DocumentSummary {
  file_hash: string;
  conversion_chain: ConversionChain | null;
  quality_report: QualityReport;
  toc_source: string;
}

export interface TocNode {
  title: string;
  href: string | null;
  fragment: string | null;
  order: number;
  section_id: string | null;
  children: TocNode[];
}

export interface TocResponse {
  document_id: string;
  toc_source: string;
  nodes: TocNode[];
}

export interface BlockLink {
  link_type: string;
  target_block_id: string;
}

export interface Block {
  id: string;
  document_id: string;
  section_id: string;
  section_path: string[];
  section_path_source: string;
  reading_order: number;
  block_type: string;
  source_role: string;
  text: string;
  source_locator: Record<string, unknown>;
  links: BlockLink[];
}

export interface SectionBlocks {
  document_id: string;
  section_id: string;
  section_title: string;
  items: Block[];
  next_cursor: number | null;
}

export interface ReadingPosition {
  document_id: string;
  section_id: string;
  block_id: string;
  selection_start: number | null;
  selection_end: number | null;
  pinned: boolean;
  updated_at: string | null;
  block_text: string | null;
}

export interface ImportJob {
  job_id: string;
  document_id: string | null;
  status: string;
  stage: string;
  progress: number;
  error_code: string | null;
  error_message: string | null;
  log_id: string;
  duplicate: boolean;
  quality: QualitySummary | null;
  warnings: string[];
  created_at: string | null;
  updated_at: string | null;
}

export interface UploadResult {
  job_id: string;
  document_id: string;
  status: string;
  duplicate: boolean;
  message: string | null;
}

export interface JobStatusResult {
  job_id: string;
  document_id: string | null;
  status: string;
  stage: string;
  progress: number;
  error_code: string | null;
}

export interface DeleteDocumentResult {
  document_id: string;
  deleted: boolean;
  source_deleted: boolean;
  partial: boolean;
  warnings: string[];
  already_deleted: boolean;
  log_id: string;
}

export type NoteType = "excerpt" | "annotation" | "question" | "ai_summary";
export type NoteOrigin = "user" | "ai";
export type NoteStatus = "active" | "source_stale" | "archived";

export interface Note {
  id: string;
  document_id: string;
  work_id: string | null;
  block_id: string;
  selection_start: number | null;
  selection_end: number | null;
  note_type: NoteType;
  origin: NoteOrigin;
  body_md: string;
  source_run_id: string | null;
  source_span_ids: string[];
  status: NoteStatus;
  revision: number;
  created_at: string | null;
  updated_at: string | null;
}

export interface NoteInput {
  document_id: string;
  block_id: string;
  note_type: NoteType;
  origin: NoteOrigin;
  body_md: string;
  selection_start?: number | null;
  selection_end?: number | null;
}

/** M6 精确检索（spec 14.4.1）：`exact_text` 由后端按原文切片，`span_id` 固定为 null。 */
export interface SearchHit {
  block_id: string;
  span_id: string | null;
  document_id: string;
  author_key: string;
  section_path: string[];
  section_path_source: "toc" | "flat";
  block_type: string;
  source_role: string;
  match_start: number;
  match_end: number;
  exact_text: string;
  /** 语义命中可为 null；M6 精确命中必填。 */
  exact_rank: number | null;
  semantic_rank: number | null;
  combined_score: number;
  matched_terms: string[];
}

export interface ExactSearchResult {
  ok: boolean;
  query: string;
  items: SearchHit[];
  partial_index: boolean;
  skipped_document_ids: string[];
  notes: string[];
}

export interface ReindexResult {
  document_id: string;
  status: string;
  row_count: number;
  tokenizer: string;
  rebuilt_at: string | null;
  /** M7：语义索引状态；未配置 Embedding 时为 not_configured。 */
  semantic_index_status: string;
  semantic_row_count: number;
}

/** M8 上下文与证据（spec 8.2.2、8.4、10.2、10.5–10.7、14.4.2）。 */

export type SourceRole =
  | "primary_text"
  | "translator_note"
  | "secondary_interpretation"
  | "ai_interpretation"
  | "learner_note";

/** 检索范围（spec 6.2）；空 document_ids 表示整个书库。 */
export interface BookScope {
  document_ids: string[];
  work_ids: string[];
  author_keys: string[];
  section_id: string | null;
  source_roles: SourceRole[];
}

/** `read_span` 输出：exact_text 由后端按坐标现切。 */
export interface SpanView {
  span_id: string;
  block_id: string;
  document_id: string;
  start: number;
  end: number;
  exact_text: string;
  quote_hash: string;
  source_role: SourceRole;
  section_id: string | null;
  section_path: string[];
  section_path_source: "toc" | "flat";
  source_locator: Record<string, unknown>;
  integrity_ok: boolean;
}

export interface NeighborBlock {
  block_id: string;
  reading_order: number;
  block_type: string;
  source_role: SourceRole;
  text: string;
  is_anchor: boolean;
  span_ids: string[];
}

export interface NeighborNote {
  note_id: string;
  block_id: string;
  note_type: NoteType;
  origin: NoteOrigin;
  status: NoteStatus;
  body_md: string;
  selection_start: number | null;
  selection_end: number | null;
}

export interface NeighborResult {
  ok: boolean;
  document_id: string;
  section_id: string | null;
  section_path: string[];
  section_path_source: "toc" | "flat";
  anchor_block_id: string;
  blocks: NeighborBlock[];
  notes: NeighborNote[];
  truncated: boolean;
  has_more_before: boolean;
  has_more_after: boolean;
  messages: string[];
}

export interface ReadingAnchor {
  work_id: string;
  edition_id: string;
  document_id: string;
  section_id: string;
  block_id: string;
  selection_start: number | null;
  selection_end: number | null;
}

export interface AnchorCandidate {
  work_id: string | null;
  work_title: string | null;
  document_id: string | null;
  section_id: string | null;
  block_id: string | null;
  section_path: string[];
}

export interface ContextResolution {
  ok: boolean;
  resolved_anchor: ReadingAnchor | null;
  resolved_scope: BookScope;
  candidates: AnchorCandidate[];
  missing: string[];
}

export interface ConceptMention {
  block_id: string;
  document_id: string;
  author_key: string;
  section_path: string[];
  match_start: number;
  match_end: number;
  exact_text: string;
  matched_term: string;
  mention_kind: "occurrence" | "definition_candidate" | "qualification";
  verification_status: "candidate";
}

export interface EvidenceItem {
  span_id: string;
  document_id: string;
  author_key: string;
  work_title: string;
  section_path: string[];
  block_id: string;
  start: number;
  end: number;
  exact_text: string;
  source_role: SourceRole;
}

export interface EvidenceGroup {
  author_key: string;
  author_name: string;
  work_ids: string[];
  items: EvidenceItem[];
  coverage: "found" | "not_in_library" | "no_relevant_passage";
}

export interface EvidencePacket {
  anchor: ReadingAnchor | null;
  scope: BookScope;
  groups: EvidenceGroup[];
  section_context: string[];
  retrieval_notes: string[];
  missing_authors: string[];
  truncated: boolean;
}

/** M11 学习会话（spec 14.5）。 */
export interface StudySession {
  id: string;
  mode: string;
  anchor: ReadingAnchor | null;
  scope: BookScope;
  requested_authors: string[];
  active_run_id: string | null;
  message_count: number;
  created_at: string | null;
  updated_at: string | null;
}

export interface StudyMessage {
  id: string;
  session_id: string;
  run_id: string | null;
  ordinal: number;
  role: string;
  content: Record<string, unknown>;
  anchor: ReadingAnchor | null;
  citations: EvidenceItem[] | null;
  origin: string;
  created_at: string | null;
}

export type SupportLevel =
  | "direct_text"
  | "commentary"
  | "anchored_interpretation"
  | "interpretation"
  | "synthesis"
  | "open_question"
  | "no_text_basis";

/** M13b：校验通过回答里的 Claim 块（12.1 answer_blocks，v1.12）。 */
export interface StudyAnswerBlock {
  claim_id: string;
  text: string;
  claim_type: string;
  frame: string;
  author_key: string | null;
  evidence_span_ids: string[];
  citation_ids: string[];
  support: SupportLevel;
}

export interface StudyRun {
  id: string;
  session_id: string;
  status: string;
  request: Record<string, unknown> | null;
  model_name: string | null;
  prompt_version: string | null;
  started_at: string | null;
  ended_at: string | null;
  error_code: string | null;
  final_payload: Record<string, unknown> | null;
  interrupt: StudyInterrupt | null;
  events_url: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface StudyInterruptCandidate {
  work_id?: string | null;
  work_title?: string | null;
  document_id?: string | null;
  section_id?: string | null;
  block_id?: string | null;
  section_path?: string[];
  author_key?: string | null;
  author_name?: string | null;
}

export interface StudyInterrupt {
  kind: "ask_user" | "await_confirmation";
  proposal_id: string | null;
  candidates: StudyInterruptCandidate[];
  missing: string[];
  prompt: string;
}

/** M14：教学模式相关 payload（socratic hint_level / close_read 续读 / compare 作者）。 */
export interface StudyTeaching {
  mode: string;
  hint_level?: number;
  next_hint_level?: number;
  socratic_exited?: boolean;
  next_passage_available?: boolean;
  requested_authors?: string[];
  missing_authors?: string[];
}

export interface AvailableAuthor {
  author_key: string;
  author_name: string;
}

export interface StudyRunCreated {
  run_id: string;
  session_id: string;
  status: string;
  events_url: string;
}

/** M15：记忆（spec 13、14.7，v1.14）。 */
export interface MemoryEvidence {
  span_id: string;
  status: string;
}

export interface Memory {
  id: string;
  memory_type: string;
  status: string;
  payload: Record<string, unknown>;
  evidence: MemoryEvidence[];
  scope_work_id: string | null;
  scope_document_id: string | null;
  source_note_id: string | null;
  source_proposal_id: string | null;
  supersedes_id: string | null;
  superseded_by: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface MemoryProposal {
  id: string;
  run_id: string | null;
  memory_type: string;
  payload: Record<string, unknown>;
  evidence: MemoryEvidence[];
  status: string;
  scope_work_id: string | null;
  scope_document_id: string | null;
  source_note_id: string | null;
  decided_at: string | null;
  created_at: string | null;
}

export interface ConceptMentionRef {
  id: string;
  span_id: string | null;
  block_id: string;
  document_id: string;
  section_id: string;
  section_path: string[];
  match_start: number;
  match_end: number;
  exact_text: string;
  matched_term: string;
  mention_kind: string;
  verification_status: string;
}

export interface Concept {
  id: string;
  work_id: string;
  canonical_name: string;
  aliases: string[];
  status: string;
  cards: Memory[];
  open_questions: string[];
  mentions: ConceptMentionRef[];
}

/** M21：数据发送去向（spec 16.5 五键）；book_parsing / index_storage / memory_and_export 恒 local。 */
export interface DataSending {
  book_parsing: "local";
  index_storage: "local";
  llm: "local" | "cloud" | "not_configured";
  embedding: "local" | "cloud" | "not_configured";
  memory_and_export: "local";
}

/** M21：GET /api/v1/settings 响应（spec 14.2，v1.20）；密钥永不回显，只返回 *_configured。 */
export interface SettingsView {
  app_host: string;
  app_port: number;
  app_data_dir: string;
  app_log_level: string;
  calibre_configured: boolean;
  calibre_converter_path: string;
  model_provider: string | null;
  model_name: string | null;
  model_base_url: string;
  model_api_key_configured: boolean;
  embedding_provider: string | null;
  embedding_model: string | null;
  embedding_base_url: string;
  embedding_api_key_configured: boolean;
  embedding_dim: number;
  embedding_batch_size: number;
  agent_max_steps: number;
  agent_max_tool_failures: number;
  retrieval_limit: number;
  retrieval_rrf_k: number;
  study_graph_enabled: boolean;
  data_sending_mode: string;
  data_sending: DataSending;
}

/** M21：PUT /api/v1/settings 请求体；省略 = 不变，null = 删除本地覆盖，空串 = 覆盖为空。 */
export interface SettingsUpdateInput {
  calibre_converter_path: string | null;
  model_provider: string | null;
  model_name: string | null;
  model_base_url: string | null;
  model_api_key: string | null;
  embedding_provider: string | null;
  embedding_model: string | null;
  embedding_base_url: string | null;
  embedding_api_key: string | null;
  embedding_dim: number | null;
}

/** M21：GET /study/runs/{id}/trace（合并 agent_events 与图节点事件）。 */
export interface StudyTraceEvent {
  sequence?: number;
  event_type?: string;
  payload?: Record<string, unknown>;
  created_at?: string | null;
  node?: string;
  session_id?: string;
  event?: string;
  attempt?: number | null;
  status?: string | null;
  elapsed_ms?: number | null;
  error_code?: string | null;
}

export interface StudyTrace {
  run_id: string;
  events: StudyTraceEvent[];
  graph_events: StudyTraceEvent[];
}
