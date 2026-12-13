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
  Capabilities,
  DeleteDocumentResult,
  DocumentDetail,
  DocumentSummary,
  Health,
  ImportJob,
  JobStatusResult,
  Note,
  NoteInput,
  NoteType,
  ReadingPosition,
  SectionBlocks,
  TocResponse,
  UploadResult,
  Work,
} from "./types";

const POLL_MS = import.meta.env.MODE === "test" ? 40 : 1000;

export const queryKeys = {
  health: ["health"] as const,
  capabilities: ["capabilities"] as const,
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

export function useCreateNote(documentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: NoteInput) => api.post<Note>("/notes", input),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.notes(documentId) }),
  });
}

export function useUpdateNote(documentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { noteId: string; body_md?: string; note_type?: NoteType }) => {
      const { noteId, ...patch } = input;
      return api.patch<Note>(`/notes/${noteId}`, patch);
    },
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.notes(documentId) }),
  });
}

export function useArchiveNote(documentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (noteId: string) => api.delete<{ note_id: string; purged: boolean }>(`/notes/${noteId}`),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.notes(documentId) }),
  });
}

export function usePurgeNote(documentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (noteId: string) =>
      api.delete<{ note_id: string; purged: boolean }>(`/notes/${noteId}`, { purge: true }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.notes(documentId) }),
  });
}
