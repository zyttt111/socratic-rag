import { useState } from "react";

import { errorText } from "../../api/client";
import { useCreateNote, useUpdateNote } from "../../api/queries";
import type { Note, NoteType } from "../../api/types";
import type { NoteDraft } from "../reader/readerStore";
import { Markdown } from "./markdown";
import { USER_NOTE_TYPES } from "./noteLabels";

interface Props {
  documentId: string;
  /** 新建笔记时的锚点。 */
  draft?: NoteDraft;
  /** 编辑已有笔记。 */
  note?: Note;
  onCancel: () => void;
  onSaved: () => void;
}

const TYPE_OPTIONS: Record<NoteType, string> = {
  annotation: "批注",
  question: "问题",
  excerpt: "摘录",
  ai_summary: "AI 摘要",
};

/** 笔记编辑器：textarea 加 Markdown 预览，保存时才写入（spec 15.3.2）。 */
export function NoteEditor({ documentId, draft, note, onCancel, onSaved }: Props) {
  const isEdit = note !== undefined;
  const [noteType, setNoteType] = useState<NoteType>(note?.note_type ?? "annotation");
  const [body, setBody] = useState(note?.body_md ?? "");
  const [preview, setPreview] = useState(false);
  const create = useCreateNote(documentId);
  const update = useUpdateNote(documentId);
  const busy = create.isPending || update.isPending;
  const error = create.error ?? update.error;
  const valid = body.trim().length > 0;

  const typeOptions: NoteType[] =
    note && !USER_NOTE_TYPES.includes(note.note_type)
      ? [...USER_NOTE_TYPES, note.note_type]
      : USER_NOTE_TYPES;

  const submit = (event: React.FormEvent) => {
    event.preventDefault();
    if (!valid || busy) {
      return;
    }
    if (note) {
      update.mutate(
        { noteId: note.id, body_md: body, note_type: noteType },
        { onSuccess: () => onSaved() },
      );
      return;
    }
    if (draft) {
      create.mutate(
        {
          document_id: documentId,
          block_id: draft.blockId,
          note_type: noteType,
          origin: "user",
          body_md: body,
          selection_start: draft.start ?? undefined,
          selection_end: draft.end ?? undefined,
        },
        { onSuccess: () => onSaved() },
      );
    }
  };

  return (
    <form className="note-editor" onSubmit={submit} aria-label={isEdit ? "编辑笔记" : "新建笔记"}>
      <div className="note-editor-head">
        <label>
          类型
          <select value={noteType} onChange={(event) => setNoteType(event.target.value as NoteType)}>
            {typeOptions.map((type) => (
              <option key={type} value={type}>
                {TYPE_OPTIONS[type]}
              </option>
            ))}
          </select>
        </label>
        <label className="note-preview-toggle">
          <input
            type="checkbox"
            checked={preview}
            onChange={(event) => setPreview(event.target.checked)}
          />
          预览
        </label>
      </div>

      {draft?.quoted ? <blockquote className="note-quoted">{draft.quoted}</blockquote> : null}

      {preview ? (
        <div className="note-preview" aria-label="Markdown 预览">
          {valid ? <Markdown text={body} /> : <p className="muted">没有可预览的内容。</p>}
        </div>
      ) : (
        <textarea
          value={body}
          rows={5}
          placeholder={draft?.quoted ? "写下你对这段文字的理解…" : "写下笔记…"}
          onChange={(event) => setBody(event.target.value)}
        />
      )}

      {error ? (
        <p className="error" role="alert">
          保存失败：{errorText(error)}
        </p>
      ) : null}

      <div className="note-editor-actions">
        <button type="button" onClick={onCancel} disabled={busy}>
          取消
        </button>
        <button type="submit" className="button" disabled={!valid || busy}>
          {busy ? "正在保存…" : "保存笔记"}
        </button>
      </div>
    </form>
  );
}
