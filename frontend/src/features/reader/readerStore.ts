/** 阅读页的瞬时状态。服务端数据走 TanStack Query，这里只放浏览器内的交互状态。 */

import { create } from "zustand";

export interface ReaderAnchor {
  blockId: string;
  sectionId: string;
  start: number | null;
  end: number | null;
}

export interface SelectionState extends ReaderAnchor {
  text: string;
  top: number;
  left: number;
  width: number;
}

export interface JumpTarget {
  sectionId: string;
  blockId?: string;
  start?: number;
  end?: number;
}

export interface HighlightTarget {
  blockId: string;
  start: number | null;
  end: number | null;
}

type ReaderTab = "notes" | "study" | "memory";

export interface NoteDraft {
  blockId: string;
  sectionId: string;
  start: number | null;
  end: number | null;
  /** 选中的原文；整段笔记为空。 */
  quoted: string | null;
}

interface ReaderState {
  sectionId: string | null;
  /** 当前章节的来源：`fallback` 表示由系统自动选择（空章节时允许顺延到下一章）。 */
  sectionSource: "fallback" | "navigation" | null;
  anchor: ReaderAnchor | null;
  selection: SelectionState | null;
  crossBlockSelection: boolean;
  pendingJump: JumpTarget | null;
  highlight: HighlightTarget | null;
  /** 高亮是否精确到字符区间；不支持 CSS Highlight API 时退化为整段高亮。 */
  highlightPrecise: boolean;
  /** 待写入的笔记：来自选区（记笔记）或整段（无选区）。 */
  noteDraft: NoteDraft | null;
  tab: ReaderTab;
  setNoteDraft: (draft: NoteDraft | null) => void;
  setSection: (sectionId: string, source: "fallback" | "navigation") => void;
  setAnchor: (anchor: ReaderAnchor | null) => void;
  setSelection: (selection: SelectionState | null) => void;
  setCrossBlockSelection: (value: boolean) => void;
  requestJump: (target: JumpTarget) => void;
  resolveJump: () => void;
  setHighlight: (highlight: HighlightTarget | null, precise?: boolean) => void;
  clearInteraction: () => void;
  setTab: (tab: ReaderTab) => void;
}

export const useReaderStore = create<ReaderState>()((set) => ({
  sectionId: null,
  sectionSource: null,
  anchor: null,
  selection: null,
  crossBlockSelection: false,
  pendingJump: null,
  highlight: null,
  highlightPrecise: false,
  noteDraft: null,
  tab: "notes",
  setNoteDraft: (noteDraft) => set({ noteDraft }),
  setSection: (sectionId, source) => set({ sectionId, sectionSource: source }),
  setAnchor: (anchor) => set({ anchor }),
  setSelection: (selection) => set({ selection }),
  setCrossBlockSelection: (crossBlockSelection) => set({ crossBlockSelection }),
  requestJump: (pendingJump) => set({ pendingJump }),
  resolveJump: () => set({ pendingJump: null }),
  setHighlight: (highlight, precise = false) =>
    set({ highlight, highlightPrecise: highlight !== null && precise }),
  clearInteraction: () =>
    set({ anchor: null, selection: null, crossBlockSelection: false, pendingJump: null }),
  setTab: (tab) => set({ tab }),
}));

/** 测试之间复置阅读器状态，避免上一次用例的章节残留。 */
export function resetReaderStore(): void {
  useReaderStore.setState({
    sectionId: null,
    sectionSource: null,
    anchor: null,
    selection: null,
    crossBlockSelection: false,
    pendingJump: null,
    highlight: null,
    highlightPrecise: false,
    noteDraft: null,
    tab: "notes",
  });
}
