import { errorText } from "../../api/client";
import { useCreateNote } from "../../api/queries";
import type { SelectionState } from "../reader/readerStore";
import { useReaderStore } from "../reader/readerStore";

interface Props {
  documentId: string;
  selection: SelectionState;
  /** 操作完成后收起工具条并清除浏览器选区。 */
  onDone: () => void;
}

/** 选中文字后的浮动工具条（EX2）。不包裹 DOM 文本，只在选区上方悬浮。 */
export function SelectionToolbar({ documentId, selection, onDone }: Props) {
  const createNote = useCreateNote(documentId);
  const setNoteDraft = useReaderStore((state) => state.setNoteDraft);
  const setTab = useReaderStore((state) => state.setTab);

  const startDraft = () => {
    setNoteDraft({
      blockId: selection.blockId,
      sectionId: selection.sectionId,
      start: selection.start,
      end: selection.end,
      quoted: selection.text,
    });
    setTab("notes");
    onDone();
  };

  const excerpt = () => {
    createNote.mutate(
      {
        document_id: documentId,
        block_id: selection.blockId,
        note_type: "excerpt",
        origin: "user",
        body_md: `> ${selection.text.replace(/\n/g, "\n> ")}`,
        selection_start: selection.start,
        selection_end: selection.end,
      },
      { onSuccess: () => onDone() },
    );
  };

  return (
    <div
      className="selection-toolbar"
      role="toolbar"
      aria-label="选中文字的操作"
      style={{ top: selection.top - 52, left: selection.left + selection.width / 2 }}
      // 按下时保留选区，否则点击按钮会先清空浏览器选区
      onMouseDown={(event) => event.preventDefault()}
    >
      <span className="selection-count">{selection.text.length} 字</span>
      <button type="button" onClick={startDraft}>
        记笔记
      </button>
      <button type="button" disabled={createNote.isPending} onClick={excerpt}>
        摘录
      </button>
      <button
        type="button"
        disabled
        title="AI 会话尚未接入，接入后可以从选中文字直接提问"
        aria-disabled="true"
      >
        提问
      </button>
      {createNote.error ? (
        <span className="error" role="alert">
          {errorText(createNote.error)}
        </span>
      ) : null}
    </div>
  );
}
