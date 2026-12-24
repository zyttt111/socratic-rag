import { useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";

import { errorText } from "../../api/client";
import {
  useArchiveNote,
  useDocuments,
  useNotesList,
  usePromoteNote,
  usePurgeNote,
  useToc,
} from "../../api/queries";
import type { Note } from "../../api/types";
import { flattenLeaves } from "../reader/readerController";
import { Markdown } from "./markdown";
import { NoteEditor } from "./NoteEditor";
import {
  formatTime,
  NOTE_STATUS_LABELS,
  NOTE_TYPE_LABELS,
} from "./noteLabels";

const ORIGIN_LABELS: Record<string, string> = {
  user: "我写的",
  ai: "AI 生成",
};

const NOTE_TYPES = Object.keys(NOTE_TYPE_LABELS) as Array<keyof typeof NOTE_TYPE_LABELS>;


function NoteCard({
  note,
  onEdit,
}: {
  note: Note;
  onEdit: (note: Note) => void;
}) {
  const archive = useArchiveNote(note.document_id);
  const purge = usePurgeNote(note.document_id);
  const promote = usePromoteNote();
  const stale = note.status === "source_stale";
  const error = archive.error ?? purge.error ?? promote.error;

  const confirmPurge = () => {
    if (window.confirm("彻底删除后无法恢复，原文引用也会一并消失。确定继续吗？")) {
      purge.mutate(note.id);
    }
  };

  return (
    <li
      className={`note-item origin-${note.origin} status-${note.status}`}
      data-testid={`note-${note.id}`}
    >
      <div className="note-head">
        <span className="badge">{NOTE_TYPE_LABELS[note.note_type] ?? note.note_type}</span>
        <span className={`badge badge-origin origin-${note.origin}`}>
          {ORIGIN_LABELS[note.origin] ?? note.origin}
        </span>
        {stale ? <span className="badge badge-stale">{NOTE_STATUS_LABELS.source_stale}</span> : null}
        {note.status === "archived" ? (
          <span className="badge">{NOTE_STATUS_LABELS.archived}</span>
        ) : null}
        <time className="note-time">{formatTime(note.updated_at ?? note.created_at)}</time>
      </div>
      <div className={`note-body ${stale ? "is-readonly" : ""}`}>
        <Markdown text={note.body_md} />
      </div>
      {stale ? (
        <p className="muted">这些笔记引用的原文已不存在，笔记本身保留，仅可阅读。</p>
      ) : (
        <div className="note-actions">
          <button type="button" onClick={() => onEdit(note)}>
            编辑
          </button>
          {note.status === "active" ? (
            <>
              <button type="button" disabled={archive.isPending} onClick={() => archive.mutate(note.id)}>
                归档
              </button>
              <button
                type="button"
                disabled={promote.isPending}
                title="把这条笔记提升为长期记忆"
                onClick={() => promote.mutate(note.id)}
              >
                提升为记忆
              </button>
            </>
          ) : null}
          <button type="button" className="danger" disabled={purge.isPending} onClick={confirmPurge}>
            彻底删除
          </button>
        </div>
      )}
      {error ? (
        <p className="error" role="alert">
          {errorText(error)}
        </p>
      ) : null}
    </li>
  );
}

/** 笔记管理页（EX5，M20，spec 15.3.4）：筛选、编辑、归档、来源已删除分组、提升为记忆。 */
export default function NotesPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const documentId = searchParams.get("document_id") ?? "";
  const sectionId = searchParams.get("section_id") ?? "";
  const status = searchParams.get("status") ?? "";
  const noteType = searchParams.get("note_type") ?? "";
  const origin = searchParams.get("origin") ?? "";

  const documentsQuery = useDocuments();
  const documents = documentsQuery.data ?? [];
  const tocQuery = useToc(documentId, documentId !== "");
  const leaves = useMemo(
    () => flattenLeaves(tocQuery.data?.nodes ?? []),
    [tocQuery.data],
  );
  const notesQuery = useNotesList({
    document_id: documentId || undefined,
    section_id: sectionId || undefined,
    status: status || undefined,
    note_type: noteType || undefined,
    origin: origin || undefined,
  });
  const notes = notesQuery.data?.items ?? [];
  const active = notes.filter((note) => note.status === "active");
  const archived = notes.filter((note) => note.status === "archived");
  const stale = notes.filter((note) => note.status === "source_stale");
  const statusFiltered = status !== "";
  const [editing, setEditing] = useState<Note | null>(null);

  const setParam = (key: string, value: string) => {
    const next = new URLSearchParams(searchParams);
    if (value) {
      next.set(key, value);
    } else {
      next.delete(key);
    }
    if (key === "document_id") {
      next.delete("section_id");
    }
    setSearchParams(next, { replace: true });
  };

  return (
    <main className="page notes-page">
      <h1>笔记管理</h1>
      <div className="memory-filters">
        <label>
          书
          <select
            value={documentId}
            onChange={(event) => setParam("document_id", event.target.value)}
          >
            <option value="">全部书籍</option>
            {documents.map((document) => (
              <option key={document.id} value={document.id}>
                {document.work_title ?? document.id}
              </option>
            ))}
          </select>
        </label>
        <label>
          章节
          <select
            value={sectionId}
            disabled={!documentId}
            onChange={(event) => setParam("section_id", event.target.value)}
          >
            <option value="">全部章节</option>
            {leaves.map((leaf) => (
              <option key={leaf.sectionId} value={leaf.sectionId}>
                {leaf.path.join(" / ")}
              </option>
            ))}
          </select>
        </label>
        <label>
          类型
          <select
            value={noteType}
            onChange={(event) => setParam("note_type", event.target.value)}
          >
            <option value="">全部</option>
            {NOTE_TYPES.map((type) => (
              <option key={type} value={type}>
                {NOTE_TYPE_LABELS[type]}
              </option>
            ))}
          </select>
        </label>
        <label>
          来源
          <select value={origin} onChange={(event) => setParam("origin", event.target.value)}>
            <option value="">全部</option>
            <option value="user">我写的</option>
            <option value="ai">AI 生成</option>
          </select>
        </label>
        <label>
          状态
          <select value={status} onChange={(event) => setParam("status", event.target.value)}>
            <option value="">全部</option>
            <option value="active">有效</option>
            <option value="source_stale">来源已删除</option>
            <option value="archived">已归档</option>
          </select>
        </label>
      </div>
      <p className="muted">笔记只保存在本机；AI 来源与用户来源分层显示，可在这里提升为长期记忆。</p>

      {notesQuery.isError ? (
        <p className="error" role="alert">
          无法读取笔记：{errorText(notesQuery.error)}
        </p>
      ) : null}
      {notesQuery.isPending ? <p className="muted">正在读取笔记…</p> : null}

      {editing ? (
        <NoteEditor
          documentId={editing.document_id}
          note={editing}
          onCancel={() => setEditing(null)}
          onSaved={() => setEditing(null)}
        />
      ) : null}

      {notesQuery.isSuccess && notes.length === 0 ? (
        <p className="empty-state">没有符合条件的笔记。</p>
      ) : null}

      {active.length > 0 && (statusFiltered ? status === "active" : true) ? (
        <section className="note-group" aria-label="有效笔记">
          <h4>有效笔记</h4>
          <ul className="note-list">
            {active.map((note) => (
              <NoteCard key={note.id} note={note} onEdit={setEditing} />
            ))}
          </ul>
        </section>
      ) : null}

      {stale.length > 0 && (statusFiltered ? status === "source_stale" : true) ? (
        <section className="note-group" aria-label="来源已删除">
          <h4>来源已删除</h4>
          <p className="muted">这些笔记引用的原文已不存在，笔记本身保留，仅可阅读。</p>
          <ul className="note-list">
            {stale.map((note) => (
              <NoteCard key={note.id} note={note} onEdit={setEditing} />
            ))}
          </ul>
        </section>
      ) : null}

      {archived.length > 0 && (statusFiltered ? status === "archived" : true) ? (
        <section className="note-group" aria-label="已归档">
          <h4>已归档</h4>
          <ul className="note-list">
            {archived.map((note) => (
              <NoteCard key={note.id} note={note} onEdit={setEditing} />
            ))}
          </ul>
        </section>
      ) : null}
    </main>
  );
}
