import { useCallback, useEffect, useRef } from "react";
import type { RefObject } from "react";

import { useSavePosition } from "../../api/queries";
import { anchorKey, topmostBlockId } from "./readerController";
import { useReaderStore } from "./readerStore";
import type { ReaderAnchor } from "./readerStore";

const SAVE_DEBOUNCE_MS = import.meta.env.MODE === "test" ? 50 : 1000;

/** 阅读位置保存（spec 7.8）：滚动停止后防抖保存；点击段落或提交选区时立即保存。 */
export function usePositionSaver(
  scrollerRef: RefObject<HTMLElement | null>,
  documentId: string,
  enabled: boolean,
) {
  const savePosition = useSavePosition(documentId);
  const lastSavedKey = useRef<string | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const sectionId = useReaderStore((state) => state.sectionId);

  const save = useCallback(
    (anchor: ReaderAnchor) => {
      const key = anchorKey(anchor);
      if (key === lastSavedKey.current) {
        return;
      }
      lastSavedKey.current = key;
      const hasRange = anchor.start !== null && anchor.end !== null;
      savePosition.mutate({
        section_id: anchor.sectionId,
        block_id: anchor.blockId,
        ...(hasRange
          ? { selection_start: anchor.start ?? undefined, selection_end: anchor.end ?? undefined }
          : {}),
      });
    },
    [savePosition],
  );

  const saveFromScroll = useCallback(() => {
    const scroller = scrollerRef.current;
    const section = useReaderStore.getState().sectionId;
    if (!scroller || !section) {
      return;
    }
    const blockId = topmostBlockId(scroller);
    if (!blockId) {
      return;
    }
    save({ blockId, sectionId: section, start: null, end: null });
  }, [save, scrollerRef]);

  useEffect(() => {
    if (!enabled) {
      return;
    }
    const scroller = scrollerRef.current;
    if (!scroller) {
      return;
    }
    const onScroll = () => {
      if (timer.current) {
        clearTimeout(timer.current);
      }
      timer.current = setTimeout(saveFromScroll, SAVE_DEBOUNCE_MS);
    };
    scroller.addEventListener("scroll", onScroll);
    return () => {
      scroller.removeEventListener("scroll", onScroll);
      if (timer.current) {
        // 切换章节时丢弃未落盘的旧章节位置，避免用新章节的 Block 配旧 section_id
        clearTimeout(timer.current);
        timer.current = null;
      }
    };
  }, [enabled, scrollerRef, saveFromScroll, sectionId]);

  return { save, saveFromScroll };
}
