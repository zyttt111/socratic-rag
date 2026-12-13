import type { NoteStatus, NoteType } from "../../api/types";

export const NOTE_TYPE_LABELS: Record<NoteType, string> = {
  excerpt: "摘录",
  annotation: "批注",
  question: "问题",
  ai_summary: "AI 摘要",
};

/** 用户在阅读器里可以手动创建的类型；AI 摘要只由会话的「保存为笔记」产生。 */
export const USER_NOTE_TYPES: NoteType[] = ["annotation", "question", "excerpt"];

export const NOTE_STATUS_LABELS: Record<NoteStatus, string> = {
  active: "有效",
  source_stale: "来源已删除",
  archived: "已归档",
};

export function formatTime(iso: string | null): string {
  if (!iso) {
    return "";
  }
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString("zh-CN", { hour12: false });
}
