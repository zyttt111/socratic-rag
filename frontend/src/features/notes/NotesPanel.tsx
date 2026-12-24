import { useState } from "react";

import { errorText } from "../../api/client";
import { useArchiveNote, useNotes, usePromoteNote, usePurgeNote } from "../../api/queries";
import type { Note } from "../../api/types";
import { useReaderStore } from "../reader/readerStore";
import type { NoteDraft } from "../reader/readerStore";
import { Markdown } from "./markdown";
import { NoteEditor } from "./NoteEditor";
import { formatTime, NOTE_STATUS_LABELS, NOTE_TYPE_LABELS } from "./noteLabels";

export interface NoteAnchorTarget {
  blockId: string;
  /** 整段笔记没有选区。 */
  start?: number;
  end?: number;
}

interface Props {
  documentId: string;
  sectionId: string | null;
  /** 当前章节已加载的段落；「当前章节」视图据此筛选。 */
  sectionBlockIds: Set<string>;
  onOpenAnchor: (target: NoteAnchorTarget) => void;
}

type View = "chapter" | "book";

function anchorOf(note: Note): NoteAnchorTarget {
  if (note.selection_start === null || note.selection_end === null) {
    return { blockId: note.block_id };
  }
  return { blockId: note.block_id, start: note.selection_start, end: note.selection_end };
}

function hasRange(note: Note): boolean {
  return note.selection_start !== null && note.selection_end !== null;
}

interface ItemProps {
  note: Note;
  onOpenAnchor: (target: NoteAnchorTarget) => void;
  onEdit: (note: Note) => void;
}

function NoteItem({ note, onOpenAnchor, onEdit }: ItemProps) {
  const documentId = note.document_id;
  const archive = useArchiveNote(documentId);
  const purge = usePurgeNote(documentId);
  const promote = usePromoteNote();
  const stale = note.status === "source_stale";
  const actionError = archive.error ?? purge.error ?? promote.error;

  const confirmPurge = () => {
    if (window.confirm("彻底删除后无法恢复，原文引用也会一并消失。确定继续吗？")) {
      purge.mutate(note.id);
    }
  };

  return (
    <li className={`note-item origin-${note.origin} status-${note.status}`}>
      <div className="note-head">
        <span className="badge">{NOTE_TYPE_LABELS[note.note_type] ?? note.note_type}</span>
        <span className={`badge badge-origin origin-${note.origin}`}>
          {note.origin === "ai" ? "AI 生成" : "我写的"}
        </span>
        {hasRange(note) ? <span className="note-flag">针对选中文字</span> : null}
        {stale ? <span className="badge badge-stale">{NOTE_STATUS_LABELS.source_stale}</span> : null}
        {note.status === "archived" ? (
          <span className="badge">{NOTE_STATUS_LABELS.archived}</span>
        ) : null}
        <time className="note-time">{formatTime(note.updated_at ?? note.created_at)}</time>
      </div>

      {stale ? (
        <div className="note-body is-readonly">
          <Markdown text={note.body_md} />
        </div>
      ) : (
        <div
          className="note-body is-jumpable"
          role="button"
          tabIndex={0}
          title="点击跳回原文"
          onClick={() => onOpenAnchor(anchorOf(note))}
          onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === " ") {
              event.preventDefault();
              onOpenAnchor(anchorOf(note));
            }
          }}
        >
          <Markdown text={note.body_md} />
        </div>
      )}

      {stale ? null : (
        <div className="note-actions">
          <button type="button" onClick={() => onEdit(note)}>
            编辑
          </button>
          <button type="button" disabled={archive.isPending} onClick={() => archive.mutate(note.id)}>
            归档
          </button>
          <button type="button" className="danger" disabled={purge.isPending} onClick={confirmPurge}>
            彻底删除
          </button>
          {note.status === "active" ? (
            <button
              type="button"
              disabled={promote.isPending}
              title="把这条笔记提升为长期记忆"
              onClick={() => promote.mutate(note.id)}
            >
              提升为记忆
            </button>
          ) : null}
        </div>
      )}
      {actionError ? (
        <p className="error" role="alert">
          {errorText(actionError)}
        </p>
      ) : null}
    </li>
  );
}

/** 阅读页右栏的笔记面板（EX2）。笔记只发送到本地后端。 */
export function NotesPanel({ documentId, sectionId, sectionBlockIds, onOpenAnchor }: Props) {
  const notesQuery = useNotes(documentId);
  const [view, setView] = useState<View>("chapter");
  const [showArchived, setShowArchived] = useState(false);
  const [editing, setEditing] = useState<Note | null>(null);
  const anchor = useReaderStore((state) => state.anchor);
  const noteDraft = useReaderStore((state) => state.noteDraft);
  const setNoteDraft = useReaderStore((state) => state.setNoteDraft);
  const setTab = useReaderStore((state) => state.setTab);

  const notes = notesQuery.data ?? [];
  const active = notes.filter((note) => note.status === "active");
  const stale = notes.filter((note) => note.status === "source_stale");
  const archived = notes.filter((note) => note.status === "archived");
  const visible =
    view === "chapter" ? active.filter((note) => sectionBlockIds.has(note.block_id)) : active;
  const draft: NoteDraft | undefined = noteDraft ?? undefined;

  const startParagraphNote = () => {
    if (!anchor) {
      return;
    }
    setNoteDraft({
      blockId: anchor.blockId,
      sectionId: anchor.sectionId,
      start: null,
      end: null,
      quoted: null,
    });
  };

  return (
    <section className="notes-panel" aria-label="笔记">
      <div className="notes-toolbar">
        <div className="segmented" role="group" aria-label="笔记范围">
          <button
            type="button"
            aria-pressed={view === "chapter"}
            onClick={() => setView("chapter")}
          >
            当前章节
          </button>
          <button type="button" aria-pressed={view === "book"} onClick={() => setView("book")}>
            全书
          </button>
        </div>
        <button
          type="button"
          className="button"
          disabled={!anchor || noteDraft !== null}
          title={anchor ? "为当前段落写一条整段批注" : "先点击一个段落"}
          onClick={startParagraphNote}
        >
          为当前段落记笔记
        </button>
      </div>

      {noteDraft ? (
        <NoteEditor
          documentId={documentId}
          draft={draft}
          onCancel={() => setNoteDraft(null)}
          onSaved={() => setNoteDraft(null)}
        />
      ) : null}
      {editing && !noteDraft ? (
        <NoteEditor
          documentId={documentId}
          note={editing}
          onCancel={() => setEditing(null)}
          onSaved={() => setEditing(null)}
        />
      ) : null}

      {notesQuery.isPending ? <p className="muted">正在读取笔记…</p> : null}
      {notesQuery.error ? (
        <p className="error" role="alert">
          无法读取笔记：{errorText(notesQuery.error)}
        </p>
      ) : null}

      {notesQuery.isSuccess && visible.length === 0 ? (
        <p className="empty-state">
          {view === "chapter" && sectionId === null
            ? "打开章节后可以查看这一章的笔记。"
            : view === "chapter"
              ? "这一章还没有笔记。选中一段文字，或点击段落后记笔记。"
              : "这本书还没有笔记。选中一段文字，或点击段落后记笔记。"}
        </p>
      ) : null}

      <ul className="note-list">
        {visible.map((note) =>
          editing?.id === note.id && !noteDraft ? null : (
            <NoteItem
              key={note.id}
              note={note}
              onOpenAnchor={onOpenAnchor}
              onEdit={(target) => {
                setTab("notes");
                setEditing(target);
              }}
            />
          ),
        )}
      </ul>

      {stale.length > 0 ? (
        <div className="note-group">
          <h4>来源已删除</h4>
          <p className="muted">这些笔记引用的原文已不存在，笔记本身保留，仅可阅读。</p>
          <ul className="note-list">
            {stale.map((note) => (
              <NoteItem
                key={note.id}
                note={note}
                onOpenAnchor={onOpenAnchor}
                onEdit={() => undefined}
              />
            ))}
          </ul>
        </div>
      ) : null}

      {archived.length > 0 ? (
        <div className="note-group">
          <button
            type="button"
            className="link-button"
            aria-expanded={showArchived}
            onClick={() => setShowArchived((open) => !open)}
          >
            {showArchived ? "隐藏已归档" : `显示已归档（${archived.length}）`}
          </button>
          {showArchived ? (
            <ul className="note-list">
              {archived.map((note) => (
                <NoteItem
                  key={note.id}
                  note={note}
                  onOpenAnchor={onOpenAnchor}
                  onEdit={(target) => setEditing(target)}
                />
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
