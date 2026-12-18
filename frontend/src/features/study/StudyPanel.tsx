import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { errorText } from "../../api/client";
import {
  useCancelStudyRun,
  useCreateStudyRun,
  useResumeStudyRun,
  useStudyMessages,
  useStudyRun,
  useStudyRunPolling,
  useStudySession,
} from "../../api/queries";
import type { StudyAnchorBody, StudyResumeBody } from "../../api/queries";
import type {
  DocumentDetail,
  EvidenceItem,
  StudyInterrupt,
  StudyMessage,
} from "../../api/types";
import { StudyInterruptCard } from "./StudyInterruptCard";
import { useReaderStore } from "../reader/readerStore";
import type { NoteAnchorTarget } from "../notes/NotesPanel";
import {
  aggregateEvents,
  isTerminalRunStatus,
  maxSequence,
  mergeEvents,
  resultMessagesFor,
  subscribeRunEvents,
} from "./studyEvents";
import type { StudyEventEnvelope } from "./studyEvents";

interface Props {
  documentId: string;
  document: DocumentDetail | undefined;
  onOpenAnchor: (target: NoteAnchorTarget) => void;
}

const ROLE_LABELS: Record<string, string> = {
  primary_text: "原文",
  translator_note: "译注",
  secondary_interpretation: "研究注释",
  ai_interpretation: "AI 解释",
  learner_note: "我的笔记",
};

function buildAnchor(document: DocumentDetail, sectionId: string, blockId: string, start: number | null, end: number | null): StudyAnchorBody | null {
  if (!document.work_id || !document.edition_id) {
    return null;
  }
  return {
    work_id: document.work_id,
    edition_id: document.edition_id,
    document_id: document.id,
    section_id: sectionId,
    block_id: blockId,
    ...(start !== null && end !== null ? { selection_start: start, selection_end: end } : {}),
  };
}

function EvidenceCards({
  citations,
  onOpenAnchor,
}: {
  citations: EvidenceItem[];
  onOpenAnchor: (target: NoteAnchorTarget) => void;
}) {
  if (citations.length === 0) {
    return null;
  }
  return (
    <ul className="evidence-card-list" aria-label="证据卡片">
      {citations.map((item) => (
        <li key={item.span_id} className="evidence-card">
          <blockquote className="evidence-quote">{item.exact_text}</blockquote>
          <div className="evidence-meta">
            <span className="evidence-work">{item.work_title || "未知作品"}</span>
            {item.section_path.length > 0 ? (
              <span className="evidence-path">{item.section_path.join(" › ")}</span>
            ) : null}
            <span className="badge">{ROLE_LABELS[item.source_role] ?? item.source_role}</span>
          </div>
          <button
            type="button"
            className="link-button"
            onClick={() => onOpenAnchor({ blockId: item.block_id, start: item.start, end: item.end })}
          >
            跳回原文
          </button>
        </li>
      ))}
    </ul>
  );
}

function MessageView({
  message,
  onOpenAnchor,
}: {
  message: StudyMessage;
  onOpenAnchor: (target: NoteAnchorTarget) => void;
}) {
  const content = message.content as {
    text?: unknown;
    validated?: unknown;
    draft?: unknown;
    needs_user_input?: unknown;
    status?: unknown;
    error_code?: unknown;
    message?: unknown;
  };
  const citations = message.citations ?? [];
  if (message.role === "user") {
    return (
      <li className="study-message role-user">
        <span className="badge">我</span>
        <p className="study-text">{String(content.text ?? "")}</p>
      </li>
    );
  }
  if (message.role === "system") {
    return (
      <li className="study-message role-system">
        <span className="badge badge-stale">{content.status === "cancelled" ? "已取消" : "未完成"}</span>
        <p className="study-text">
          {String(content.message ?? "")}
          {typeof content.error_code === "string" ? `（${content.error_code}）` : ""}
        </p>
        <EvidenceCards citations={citations} onOpenAnchor={onOpenAnchor} />
      </li>
    );
  }
  const validated = content.validated === true;
  return (
    <li className="study-message role-assistant">
      <span className="badge badge-origin origin-ai">
        {validated ? "AI 回答" : "AI 草稿"}
      </span>
      {validated ? (
        <span className="badge" title="已通过 M13 结构、Span 白名单与引文校验">
          已校验
        </span>
      ) : (
        <span className="badge badge-unvalidated" title="尚未经过 M13 结构与证据校验">
          未经 M13 校验
        </span>
      )}
      <p className="study-text">{String(content.text ?? "")}</p>
      <EvidenceCards citations={citations} onOpenAnchor={onOpenAnchor} />
    </li>
  );
}

/** 阅读页右栏会话面板（M11/EX3）。流式状态是临时的，会话与消息以服务端为准。 */
export function StudyPanel({ documentId, document, onOpenAnchor }: Props) {
  const anchor = useReaderStore((state) => state.anchor);
  const [query, setQuery] = useState("");
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const [events, setEvents] = useState<StudyEventEnvelope[]>([]);
  const [cancelling, setCancelling] = useState(false);
  const [streamError, setStreamError] = useState(false);
  const [runError, setRunError] = useState<string | null>(null);
  const [reconnectToken, setReconnectToken] = useState(0);
  // 降级轮询已经确认的终态（SSE 断了也要能结束“思考中”）
  const [polledTerminal, setPolledTerminal] = useState<"completed" | "failed" | "cancelled" | null>(
    null,
  );
  const [interrupt, setInterrupt] = useState<StudyInterrupt | null>(null);
  const [interruptError, setInterruptError] = useState<string | null>(null);
  const [resuming, setResuming] = useState(false);

  const studyAnchor = useMemo(() => {
    if (!document || !anchor) {
      return null;
    }
    return buildAnchor(document, anchor.sectionId, anchor.blockId, anchor.start, anchor.end);
  }, [document, anchor]);

  const sessionQuery = useStudySession(studyAnchor);
  const sessionId = sessionQuery.data?.id ?? null;
  const messagesQuery = useStudyMessages(sessionId);
  const createRun = useCreateStudyRun();
  const cancelRun = useCancelStudyRun();
  const resumeRun = useResumeStudyRun();
  // 刷新恢复：active_run_id 指向 awaiting_confirmation 时从 GET /study/runs/{id} 取 interrupt
  const activeRunQuery = useStudyRun(activeRunId, activeRunId !== null);
  const messagesRefetch = messagesQuery.refetch;
  const refetchMessages = useCallback(() => {
    void messagesRefetch();
  }, [messagesRefetch]);

  // 刷新恢复：会话响应带 active_run_id 时重连该 Run
  useEffect(() => {
    const active = sessionQuery.data?.active_run_id ?? null;
    if (active && !activeRunId) {
      setActiveRunId(active);
      setEvents([]);
    }
  }, [sessionQuery.data?.active_run_id, activeRunId]);

  const runQuery = useStudyRunPolling(activeRunId, streamError);

  // SSE 订阅；出错降级为轮询 GET /study/runs/{id}
  useEffect(() => {
    if (!activeRunId || streamError) {
      return;
    }
    const eventsUrl = `/api/v1/study/runs/${activeRunId}/events`;
    const unsubscribe = subscribeRunEvents(eventsUrl, {
      afterSequence: maxSequence(events),
      onEvent: (event) => setEvents((seen) => mergeEvents(seen, event)),
      onError: () => setStreamError(true),
    });
    return unsubscribe;
    // events 只用于取当前最大 sequence；重连由 reconnectToken 驱动
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeRunId, reconnectToken, streamError]);

  // 降级轮询结果：Run 终态后恢复 SSE 重连拉取剩余事件（若有）
  useEffect(() => {
    if (!streamError || !activeRunId) {
      return;
    }
    const status = runQuery.data?.status;
    if (status && isTerminalRunStatus(status)) {
      setStreamError(false);
      setPolledTerminal(status as "completed" | "failed" | "cancelled");
      setReconnectToken((value) => value + 1);
      refetchMessages();
    }
  }, [streamError, activeRunId, runQuery.data?.status, refetchMessages]);

  const aggregate = useMemo(() => {
    if (polledTerminal && events.length === 0) {
      return { ...aggregateEvents([]), status: polledTerminal };
    }
    return aggregateEvents(events);
  }, [events, polledTerminal]);

  // 从 Run 视图恢复 interrupt（刷新后卡片仍在，不依赖浏览器内存）
  useEffect(() => {
    const data = activeRunQuery.data;
    if (data && data.status === "awaiting_confirmation" && data.interrupt) {
      setInterrupt(data.interrupt);
    }
    if (data && isTerminalRunStatus(data.status)) {
      setInterrupt(null);
    }
  }, [activeRunQuery.data]);

  // SSE 事件里出现中断时也更新卡片
  useEffect(() => {
    if (aggregate.awaiting && aggregate.awaitingKind && activeRunQuery.data?.interrupt) {
      setInterrupt(activeRunQuery.data.interrupt);
    }
  }, [aggregate.awaiting, aggregate.awaitingKind, activeRunQuery.data?.interrupt]);

  const awaiting = aggregate.awaiting || interrupt !== null;
  const runTerminal = aggregate.status !== "streaming" && !awaiting;
  const pending = activeRunId !== null && !runTerminal && !awaiting;

  // 终态后刷新消息列表，并以服务端消息为准
  const wasTerminal = useRef(false);
  useEffect(() => {
    if (activeRunId && runTerminal) {
      if (!wasTerminal.current) {
        wasTerminal.current = true;
        setCancelling(false);
        refetchMessages();
      }
    } else {
      wasTerminal.current = false;
    }
  }, [activeRunId, runTerminal, refetchMessages]);

  const onSubmit = useCallback(() => {
    const text = query.trim();
    if (!text || !sessionId || !studyAnchor) {
      return;
    }
    setRunError(null);
    setEvents([]);
    setStreamError(false);
    setPolledTerminal(null);
    setInterrupt(null);
    setInterruptError(null);
    createRun.mutate(
      { session_id: sessionId, query: text, mode: "locate", anchor: studyAnchor },
      {
        onSuccess: (created) => {
          if (created) {
            setActiveRunId(created.run_id);
            setQuery("");
          }
        },
        onError: (error) => setRunError(errorText(error)),
      },
    );
  }, [query, sessionId, studyAnchor, createRun]);

  const onResume = useCallback(
    (body: StudyResumeBody) => {
      if (!activeRunId) {
        return;
      }
      setResuming(true);
      setInterruptError(null);
      resumeRun.mutate(
        { runId: activeRunId, body },
        {
          onSuccess: (updated) => {
            setResuming(false);
            if (updated?.status === "awaiting_confirmation" && updated.interrupt) {
              setInterrupt(updated.interrupt);
            } else {
              setInterrupt(null);
            }
            setReconnectToken((value) => value + 1);
            refetchMessages();
          },
          onError: (error) => {
            setResuming(false);
            setInterruptError(errorText(error));
          },
        },
      );
    },
    [activeRunId, resumeRun, refetchMessages],
  );

  const onCancel = useCallback(() => {
    if (!activeRunId) {
      return;
    }
    setCancelling(true);
    cancelRun.mutate(activeRunId, {
      onError: (error) => {
        setCancelling(false);
        setRunError(errorText(error));
      },
    });
  }, [activeRunId, cancelRun]);

  const messages = messagesQuery.data ?? [];
  const runResults = activeRunId ? resultMessagesFor(messages, activeRunId) : [];

  return (
    <section className="study-panel" aria-label="AI 会话">
      {!anchor ? (
        <p className="side-placeholder">点击段落或选中文字，即可从当前段落提问。</p>
      ) : null}
      {sessionQuery.error ? (
        <p className="error" role="alert">
          无法打开会话：{errorText(sessionQuery.error)}
        </p>
      ) : null}
      {messagesQuery.error ? (
        <p className="error" role="alert">
          无法读取会话消息：{errorText(messagesQuery.error)}
        </p>
      ) : null}

      <ul className="study-message-list">
        {messages.map((message) => (
          <MessageView key={message.id} message={message} onOpenAnchor={onOpenAnchor} />
        ))}
      </ul>

      {pending ? (
        <div className="study-run-status" role="status">
          {cancelling ? <span>正在取消…</span> : <span>正在思考…</span>}
          {aggregate.tools.length > 0 ? (
            <ul className="study-tools">
              {aggregate.tools.map((tool, index) => (
                <li key={`${tool.name}:${index}`} className={tool.ok === false ? "error" : ""}>
                  {tool.name}
                  {tool.ok === false && tool.code ? `（${tool.code}）` : ""}
                  {tool.ok === true ? " 完成" : ""}
                </li>
              ))}
            </ul>
          ) : null}
          <button type="button" className="button" disabled={cancelling} onClick={onCancel}>
            取消
          </button>
        </div>
      ) : null}

      {awaiting && interrupt ? (
        <StudyInterruptCard
          interrupt={interrupt}
          memoryType={aggregate.memoryType}
          busy={resuming}
          error={interruptError}
          onSubmit={onResume}
        />
      ) : null}

      {runTerminal ? (
        <div className={`study-run-status status-${aggregate.status}`} role="status">
          {aggregate.status === "cancelled" ? <span>已取消。</span> : null}
          {aggregate.status === "failed" ? (
            <span>失败：{aggregate.errorCode ?? "未知错误"}</span>
          ) : null}
          {aggregate.status === "completed" && runResults.length === 0 ? (
            <span>已完成。</span>
          ) : null}
        </div>
      ) : null}

      {aggregate.status === "completed" && aggregate.evidenceSpanIds.length > 0 && runResults.length === 0 ? (
        <p className="muted">已收集 {aggregate.evidenceSpanIds.length} 条证据。</p>
      ) : null}

      {runError ? (
        <p className="error" role="alert">
          {runError}
        </p>
      ) : null}

      <form
        className="study-input"
        onSubmit={(event) => {
          event.preventDefault();
          onSubmit();
        }}
      >
        <textarea
          value={query}
          placeholder={anchor ? "就当前段落提问…" : "先点击一个段落或选中文字"}
          disabled={!anchor || pending}
          onChange={(event) => setQuery(event.target.value)}
        />
        <button
          type="submit"
          className="button"
          disabled={!anchor || pending || query.trim().length === 0 || !sessionId}
        >
          发送
        </button>
      </form>
      {documentId ? null : null}
    </section>
  );
}
