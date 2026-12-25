/** 服务端状态的唯一入口（TanStack Query）。组件不直接 fetch。 */

import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import { ApiError, api } from "./client";
import type {
  Author,
  Block,
  BookScope,
  Capabilities,
  DeleteDocumentResult,
  DocumentDetail,
  DocumentSummary,
  Health,
  Concept,
  ImportJob,
  Memory,
  MemoryProposal,
  JobStatusResult,
  Note,
  NoteInput,
  NoteType,
  ReadingPosition,
  ReindexResult,
  SectionBlocks,
  SettingsUpdateInput,
  SettingsView,
  StudyMessage,
  StudyRun,
  StudyRunCreated,
  StudySession,
  StudyTrace,
  TocResponse,
  UploadResult,
  Work,
} from "./types";

const POLL_MS = import.meta.env.MODE === "test" ? 40 : 1000;

export const queryKeys = {
  health: ["health"] as const,
  capabilities: ["capabilities"] as const,
  settings: ["settings"] as const,
  works: ["works"] as const,
  documents: ["documents"] as const,
  document: (documentId: string) => ["document", documentId] as const,
  toc: (documentId: string) => ["toc", documentId] as const,
  blocks: (documentId: string, sectionId: string) =>
    ["blocks", documentId, sectionId] as const,
  position: (documentId: string) => ["position", documentId] as const,
  notes: (documentId: string) => ["notes", documentId] as const,
};

export const TERMINAL_JOB_STATUSES = new Set(["ready", "failed", "cancelled"]);

export function isTerminalJob(status: string): boolean {
  return TERMINAL_JOB_STATUSES.has(status);
}

/** 尚未到终态的文档：仍在导入或删除中，书库页需要轮询。 */
export function hasPendingDocuments(documents: DocumentSummary[] | undefined): boolean {
  return Boolean(
    documents?.some((document) => document.status !== "ready" && document.status !== "failed"),
  );
}

// ---------------------------------------------------------------------------
// 服务状态
// ---------------------------------------------------------------------------

export function useHealth() {
  return useQuery({
    queryKey: queryKeys.health,
    queryFn: () => api.get<Health>("/health"),
    retry: false,
    refetchInterval: 30000,
  });
}

export function useCapabilities() {
  return useQuery({
    queryKey: queryKeys.capabilities,
    queryFn: () => api.get<Capabilities>("/capabilities"),
    retry: false,
    refetchInterval: 30000,
  });
}

/** M21：设置页数据（GET /api/v1/settings，非敏感 + 数据发送模式）。 */
export function useSettings() {
  return useQuery({
    queryKey: queryKeys.settings,
    queryFn: () => api.get<SettingsView>("/settings"),
    retry: false,
  });
}

/** M21：PUT /api/v1/settings；成功后刷新 settings / capabilities / health。 */
export function useUpdateSettings() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: Partial<SettingsUpdateInput>) =>
      api.put<SettingsView>("/settings", body),
    onSuccess: (data) => {
      if (data) {
        queryClient.setQueryData(queryKeys.settings, data);
      }
      void queryClient.invalidateQueries({ queryKey: queryKeys.settings });
      void queryClient.invalidateQueries({ queryKey: queryKeys.capabilities });
      void queryClient.invalidateQueries({ queryKey: queryKeys.health });
    },
  });
}

/** M21：重建单本文档的精确／语义索引（POST /documents/{id}/reindex）。 */
export function useReindexDocument() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (documentId: string) =>
      api.post<ReindexResult>(`/documents/${documentId}/reindex`),
    onSuccess: (_data, documentId) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.documents });
      void queryClient.invalidateQueries({ queryKey: queryKeys.document(documentId) });
    },
  });
}

/** M21：简化 Trace（GET /study/runs/{id}/trace，合并 agent_events 与图节点事件）。 */
export function useStudyTrace(runId: string | null) {
  return useQuery({
    queryKey: ["study-trace", runId] as const,
    queryFn: () => api.get<StudyTrace>(`/study/runs/${runId}/trace`),
    enabled: runId !== null,
    retry: false,
  });
}

// ---------------------------------------------------------------------------
// 书库
// ---------------------------------------------------------------------------

interface WorksPage {
  items: Work[];
  next_cursor: string | null;
}

export function useWorks() {
  return useInfiniteQuery({
    queryKey: queryKeys.works,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam }) =>
      api.get<WorksPage>("/works", { limit: 50, cursor: pageParam }),
    getNextPageParam: (last) => last?.next_cursor ?? undefined,
    select: (data) => ({
      works: data.pages.flatMap((page) => page?.items ?? []),
      nextCursor: data.pages[data.pages.length - 1]?.next_cursor ?? null,
    }),
  });
}

export function useAuthors() {
  return useQuery({
    queryKey: ["authors"] as const,
    queryFn: () => api.get<{ items: Author[] }>("/authors"),
    select: (data) => data?.items ?? [],
  });
}

export function useDocuments() {
  return useQuery({
    queryKey: queryKeys.documents,
    queryFn: async () =>
      (await api.get<{ items: DocumentSummary[] }>("/documents"))?.items ?? [],
    refetchInterval: (current) => (hasPendingDocuments(current.state.data) ? POLL_MS : false),
  });
}

export function useDocumentDetail(documentId: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.document(documentId),
    queryFn: () => api.get<DocumentDetail>(`/documents/${documentId}`),
    enabled,
  });
}

export function useUploadImport() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (file: File) => api.upload<UploadResult>("/imports", file),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.documents });
      void queryClient.invalidateQueries({ queryKey: queryKeys.works });
    },
  });
}

export function useImportJob(jobId: string | null) {
  return useQuery({
    queryKey: ["import-job", jobId] as const,
    queryFn: () => api.get<ImportJob>(`/imports/${jobId}`),
    enabled: jobId !== null,
    refetchInterval: (current) =>
      isTerminalJob(current.state.data?.status ?? "") ? false : POLL_MS,
  });
}

/** 重试会创建新的 Job，调用方要用返回的 `job_id` 继续轮询。 */
export function useRetryImport() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (jobId: string) => api.post<JobStatusResult>(`/imports/${jobId}/retry`),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.documents }),
  });
}

export function useCancelImport() {
  return useMutation({
    mutationFn: (jobId: string) => api.delete<JobStatusResult>(`/imports/${jobId}`),
  });
}

export interface DeleteDocumentOptions {
  documentId: string;
  deleteSource: boolean;
}

export function useDeleteDocument() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ documentId, deleteSource }: DeleteDocumentOptions) =>
      api.delete<DeleteDocumentResult>(`/documents/${documentId}`, {
        delete_source: deleteSource,
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.works });
      void queryClient.invalidateQueries({ queryKey: queryKeys.documents });
    },
  });
}

// ---------------------------------------------------------------------------
// 阅读
// ---------------------------------------------------------------------------

export function useToc(documentId: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.toc(documentId),
    queryFn: () => api.get<TocResponse>(`/documents/${documentId}/toc`),
    enabled,
  });
}

export function useSectionBlocks(documentId: string, sectionId: string | null) {
  return useInfiniteQuery({
    queryKey: queryKeys.blocks(documentId, sectionId ?? ""),
    initialPageParam: null as number | null,
    queryFn: ({ pageParam }) =>
      api.get<SectionBlocks>(`/documents/${documentId}/sections/${sectionId}/blocks`, {
        limit: 200,
        cursor: pageParam,
      }),
    getNextPageParam: (last) => last?.next_cursor ?? undefined,
    enabled: sectionId !== null,
    select: (data) => ({
      blocks: data.pages.flatMap((page) => page?.items ?? []),
      sectionTitle: data.pages[0]?.section_title ?? "",
      nextCursor: data.pages[data.pages.length - 1]?.next_cursor ?? null,
    }),
  });
}

export function useReadBlock(blockId: string | null) {
  return useQuery({
    queryKey: ["block", blockId] as const,
    queryFn: () => api.get<Block>(`/blocks/${blockId}`),
    enabled: blockId !== null,
    staleTime: Infinity,
  });
}

export type PositionState =
  | { status: "none" }
  | { status: "ok"; position: ReadingPosition }
  | { status: "stale" };

/** 204 表示从未保存；POSITION_STALE 表示位置失效，两者都不是异常。 */
export function useReadingPosition(documentId: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.position(documentId),
    queryFn: async (): Promise<PositionState> => {
      try {
        const position = await api.get<ReadingPosition>(`/documents/${documentId}/position`);
        return position ? { status: "ok", position } : { status: "none" };
      } catch (error) {
        if (error instanceof ApiError && error.is("POSITION_STALE")) {
          return { status: "stale" };
        }
        throw error;
      }
    },
    enabled,
    retry: false,
    gcTime: 0,
  });
}

export interface SavePositionBody {
  section_id: string;
  block_id: string;
  selection_start?: number | null;
  selection_end?: number | null;
}

export function useSavePosition(documentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: SavePositionBody) =>
      api.put<ReadingPosition>(`/documents/${documentId}/position`, body),
    onSuccess: () => {
      // 位置以服务端为准；下次打开重新读取
      queryClient.removeQueries({ queryKey: queryKeys.position(documentId) });
    },
  });
}

// ---------------------------------------------------------------------------
// 笔记（EX1 数据层的前端入口）
// ---------------------------------------------------------------------------

export function useNotes(documentId: string) {
  return useQuery({
    queryKey: queryKeys.notes(documentId),
    queryFn: async () =>
      (await api.get<{ items: Note[]; total: number }>("/notes", { document_id: documentId }))
        ?.items ?? [],
  });
}

/** EX5（M20）：/notes 页的筛选查询，参数直接对应 GET /notes。 */
export interface NoteListFilters {
  document_id?: string;
  work_id?: string;
  section_id?: string;
  status?: string;
  note_type?: string;
  origin?: string;
}

export function useNotesList(filters: NoteListFilters = {}, enabled = true) {
  return useQuery({
    queryKey: ["notes", "list", filters] as const,
    queryFn: async () =>
      (await api.get<{ items: Note[]; total: number }>("/notes", {
        document_id: filters.document_id,
        work_id: filters.work_id,
        section_id: filters.section_id,
        status: filters.status,
        note_type: filters.note_type,
        origin: filters.origin,
      })) ?? { items: [], total: 0 },
    enabled,
  });
}

export function useCreateNote(documentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: NoteInput) => api.post<Note>("/notes", input),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.notes(documentId) });
      void queryClient.invalidateQueries({ queryKey: ["notes", "list"] });
    },
  });
}

export function useUpdateNote(documentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { noteId: string; body_md?: string; note_type?: NoteType }) => {
      const { noteId, ...patch } = input;
      return api.patch<Note>(`/notes/${noteId}`, patch);
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.notes(documentId) });
      void queryClient.invalidateQueries({ queryKey: ["notes", "list"] });
    },
  });
}

export function useArchiveNote(documentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (noteId: string) => api.delete<{ note_id: string; purged: boolean }>(`/notes/${noteId}`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.notes(documentId) });
      void queryClient.invalidateQueries({ queryKey: ["notes", "list"] });
    },
  });
}

export function usePurgeNote(documentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (noteId: string) =>
      api.delete<{ note_id: string; purged: boolean }>(`/notes/${noteId}`, { purge: true }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.notes(documentId) });
      void queryClient.invalidateQueries({ queryKey: ["notes", "list"] });
    },
  });
}

// ---------------------------------------------------------------------------
// 学习会话（M11，spec 14.5）
// ---------------------------------------------------------------------------

export interface StudyAnchorBody {
  work_id: string;
  edition_id: string;
  document_id: string;
  section_id: string;
  block_id: string;
  selection_start?: number | null;
  selection_end?: number | null;
}

/** 阅读模式会话按 `(document_id, mode)` 幂等创建；请求体变化时自动重新获取。 */
export function useStudySession(anchor: StudyAnchorBody | null, mode = "locate") {
  const anchorKey = anchor
    ? `${anchor.document_id}:${anchor.section_id}:${anchor.block_id}:${anchor.selection_start ?? ""}:${anchor.selection_end ?? ""}`
    : "";
  return useQuery({
    queryKey: ["study-session", anchor?.document_id ?? "", mode, anchorKey] as const,
    queryFn: () =>
      api.post<StudySession>("/study/sessions", {
        anchor,
        scope: anchor ? { document_ids: [anchor.document_id] } : { document_ids: [] },
        mode,
      }),
    enabled: anchor !== null,
    staleTime: Infinity,
  });
}

/** M14：跨作者对比会话（书库范围，无 Anchor）按 `(mode, author_keys)` 幂等创建。 */
export function useCompareStudySession(authorKeys: string[]) {
  const key = [...authorKeys].sort().join(",");
  return useQuery({
    queryKey: ["study-session", "compare", key] as const,
    queryFn: () =>
      api.post<StudySession>("/study/sessions", {
        anchor: null,
        scope: { document_ids: [], author_keys: authorKeys },
        mode: "compare",
      }),
    enabled: authorKeys.length > 0,
    staleTime: Infinity,
  });
}

export function useAvailableAuthors(enabled = true) {
  return useQuery({
    queryKey: ["authors"] as const,
    queryFn: () => api.get<{ items: Author[] }>("/authors"),
    select: (data) => data?.items ?? [],
    enabled,
  });
}

export function useStudyMessages(sessionId: string | null) {
  return useQuery({
    queryKey: ["study-messages", sessionId] as const,
    queryFn: async () =>
      (await api.get<{ session_id: string; items: StudyMessage[]; total: number }>(
        `/study/sessions/${sessionId}/messages`,
      ))?.items ?? [],
    enabled: sessionId !== null,
  });
}

export function useStudyRun(runId: string | null, enabled = true) {
  return useQuery({
    queryKey: ["study-run", runId] as const,
    queryFn: () => api.get<StudyRun>(`/study/runs/${runId}`),
    enabled: runId !== null && enabled,
    // SSE 断开时由调用方驱动轮询；这里只暴露数据
    retry: false,
  });
}

/** SSE 降级时的轮询：每 POLL_MS 取一次 Run，终态自动停止。 */
export function useStudyRunPolling(runId: string | null, enabled: boolean) {
  return useQuery({
    queryKey: ["study-run-poll", runId] as const,
    queryFn: () => api.get<StudyRun>(`/study/runs/${runId}`),
    enabled: runId !== null && enabled,
    refetchInterval: (current) =>
      current.state.data && isTerminalRunStatus(current.state.data.status) ? false : POLL_MS,
    retry: false,
  });
}

export function isTerminalRunStatus(status: string): boolean {
  return status === "completed" || status === "failed" || status === "cancelled";
}

export function useCreateStudyRun() {
  return useMutation({
    mutationFn: (body: {
      session_id: string;
      query: string;
      mode: string;
      anchor: StudyAnchorBody | null;
      scope?: BookScope;
      client_context?: Record<string, unknown>;
    }) => api.post<StudyRunCreated>("/study/runs", body),
  });
}

/** M13b：用户显式选择「转为一般性讨论」，后端在同一会话创建新 Run。 */
export function useGeneralDiscussionRun() {
  return useMutation({
    mutationFn: (runId: string) =>
      api.post<StudyRunCreated>(`/study/runs/${runId}/general-discussion`),
  });
}

export function useCancelStudyRun() {
  return useMutation({
    mutationFn: (runId: string) => api.post<StudyRun>(`/study/runs/${runId}/cancel`),
  });
}

export interface StudyResumeBody {
  proposal_id?: string | null;
  decision: "approve" | "reject" | "edit_approve" | "select";
  edited_payload?: Record<string, unknown> | null;
  selected_choice?: string | null;
}

export function useResumeStudyRun() {
  return useMutation({
    mutationFn: ({ runId, body }: { runId: string; body: StudyResumeBody }) =>
      api.post<StudyRun>(`/study/runs/${runId}/resume`, body),
  });
}


// ---------------------------------------------------------------------------
// 记忆与概念（M15，spec 14.7）
// ---------------------------------------------------------------------------

export interface MemoryListFilters {
  memory_type?: string;
  status?: string;
  work_id?: string;
  concept_id?: string;
  include_global?: boolean;
}

export function useMemories(filters: MemoryListFilters = {}, enabled = true) {
  return useQuery({
    queryKey: ["memories", filters] as const,
    queryFn: async () =>
      (await api.get<{ items: Memory[]; total: number }>("/memories", {
        memory_type: filters.memory_type,
        status: filters.status,
        work_id: filters.work_id,
        concept_id: filters.concept_id,
        include_global: filters.include_global,
      })) ?? { items: [], total: 0 },
    enabled,
  });
}

export function useMemoryProposals(filters: { status?: string; scope_work_id?: string } = {}, enabled = true) {
  return useQuery({
    queryKey: ["memory-proposals", filters] as const,
    queryFn: async () =>
      (await api.get<{ items: MemoryProposal[]; total: number }>("/memory-proposals", {
        status: filters.status ?? "pending",
        scope_work_id: filters.scope_work_id,
      })) ?? { items: [], total: 0 },
    enabled,
  });
}

function invalidateMemory(queryClient: ReturnType<typeof useQueryClient>) {
  void queryClient.invalidateQueries({ queryKey: ["memories"] });
  void queryClient.invalidateQueries({ queryKey: ["memory-proposals"] });
  void queryClient.invalidateQueries({ queryKey: ["concepts"] });
}

export function useApproveProposal() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ proposalId, editedPayload }: { proposalId: string; editedPayload?: Record<string, unknown> | null }) =>
      api.post<{ proposal: MemoryProposal; memory: Memory }>(`/memory-proposals/${proposalId}/approve`, {
        edited_payload: editedPayload ?? null,
      }),
    onSuccess: () => invalidateMemory(queryClient),
  });
}

export function useRejectProposal() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (proposalId: string) =>
      api.post<{ proposal: MemoryProposal }>(`/memory-proposals/${proposalId}/reject`),
    onSuccess: () => invalidateMemory(queryClient),
  });
}

export function useCancelProposal() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (proposalId: string) =>
      api.post<{ proposal: MemoryProposal }>(`/memory-proposals/${proposalId}/cancel`),
    onSuccess: () => invalidateMemory(queryClient),
  });
}

export function useReviseMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ memoryId, payload }: { memoryId: string; payload: Record<string, unknown> }) =>
      api.patch<{ memory: Memory; superseded: Memory | null }>(`/memories/${memoryId}`, { payload }),
    onSuccess: () => invalidateMemory(queryClient),
  });
}

export function useRevokeMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ memoryId, reason }: { memoryId: string; reason?: string | null }) =>
      api.post<Memory>(`/memories/${memoryId}/revoke`, { reason: reason ?? null }),
    onSuccess: () => invalidateMemory(queryClient),
  });
}

export function useCreateMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: {
      memory_type: string;
      payload: Record<string, unknown>;
      scope_work_id?: string | null;
      scope_document_id?: string | null;
      source_note_id?: string | null;
      evidence_span_ids?: string[];
    }) => api.post<Memory>("/memories", body),
    onSuccess: () => invalidateMemory(queryClient),
  });
}

export function usePromoteNote() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (noteId: string) => api.post<Memory>(`/notes/${noteId}/promote`),
    onSuccess: () => invalidateMemory(queryClient),
  });
}

export function useConcepts(workId?: string, enabled = true) {
  return useQuery({
    queryKey: ["concepts", workId ?? ""] as const,
    queryFn: async () =>
      (await api.get<{ items: Concept[]; total: number }>("/concepts", { work_id: workId })) ?? {
        items: [],
        total: 0,
      },
    enabled,
  });
}

export function useConcept(conceptId: string | null) {
  return useQuery({
    queryKey: ["concept", conceptId] as const,
    queryFn: () => api.get<Concept>(`/concepts/${conceptId}`),
    enabled: conceptId !== null,
  });
}
