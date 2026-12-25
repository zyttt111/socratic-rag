import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";

import { errorText } from "../../api/client";
import {
  useCancelStudyRun,
  useCreateStudyRun,
  useGeneralDiscussionRun,
  useResumeStudyRun,
  useStudyMessages,
  useStudyRun,
  useStudyRunPolling,
  useStudySession,
} from "../../api/queries";
import type { StudyAnchorBody, StudyResumeBody } from "../../api/queries";
import type {
  BookScope,
  DocumentDetail,
  EvidenceItem,
  StudyAnswerBlock,
  StudyInterrupt,
  StudyMessage,
  StudyTeaching,
  SupportLevel,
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

const MODE_LABELS: Record<string, string> = {
  locate: "定位原文",
  close_read: "逐句精读",
  socratic: "苏格拉底",
};

const HINT_LABELS: Record<number, string> = {
  0: "只提一个诊断问题",
  1: "指出需要重读的句子",
  2: "提示关键词或论证关系",
  3: "给出部分解释",
  4: "完整参考解释",
};

function asTeaching(value: unknown): StudyTeaching | null {
  if (typeof value !== "object" || value === null) {
    return null;
  }
  const record = value as { mode?: unknown };
  return typeof record.mode === "string" ? (value as StudyTeaching) : null;
}

const ROLE_LABELS: Record<string, string> = {
  primary_text: "原文",
  translator_note: "译注",
  secondary_interpretation: "研究注释",
  ai_interpretation: "AI 解释",
  learner_note: "我的笔记",
};

/** M13b：Claim 支持度徽章与说明（12.1 v1.12）。 */
export const SUPPORT_LABELS: Record<SupportLevel, string> = {
  direct_text: "原文直证",
  commentary: "注释依据",
  anchored_interpretation: "有证据的 AI 解释",
  interpretation: "AI 解释",
  synthesis: "AI 综合",
  open_question: "待定问题",
  no_text_basis: "无原文依据",
};

function asAnswerBlocks(value: unknown): StudyAnswerBlock[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return value.filter(
    (item): item is StudyAnswerBlock =>
      typeof item === "object" &&
      item !== null &&
      typeof (item as { claim_id?: unknown }).claim_id === "string" &&
      typeof (item as { text?: unknown }).text === "string",
  );
}

function citationForSpan(
  citations: EvidenceItem[],
  spanId: string,
): EvidenceItem | undefined {
  return citations.find((item) => item.span_id === spanId);
}

function ClaimEvidence({
  claim,
  citations,
  onOpenAnchor,
}: {
  claim: StudyAnswerBlock;
  citations: EvidenceItem[];
  onOpenAnchor: (target: NoteAnchorTarget) => void;
}) {
  const items = claim.evidence_span_ids
    .map((spanId) => citationForSpan(citations, spanId))
    .filter((item): item is EvidenceItem => item !== undefined);
  if (items.length === 0) {
    return null;
  }
  return <EvidenceCards citations={items} onOpenAnchor={onOpenAnchor} />;
}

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
    discussion_mode?: unknown;
    disclaimer?: unknown;
    answer_status?: unknown;
    answer_blocks?: unknown;
    teaching?: unknown;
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
  const discussionMode = content.discussion_mode === true;
  const answerBlocks = validated ? asAnswerBlocks(content.answer_blocks) : [];
  if (discussionMode) {
    return (
      <li className="study-message role-assistant discussion-message">
        <span className="badge badge-origin origin-ai">AI 一般性讨论</span>
        <span className="badge badge-unvalidated">无原文依据</span>
        <p className="study-text">{String(content.text ?? "")}</p>
        <p className="study-discussion-disclaimer">
          {String(content.disclaimer ?? "该段为一般性讨论，无当前书库原文依据。")}
        </p>
      </li>
    );
  }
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
      {(() => {
        const teaching = asTeaching(content.teaching);
        if (!teaching || teaching.mode !== "socratic") {
          return null;
        }
        const level = teaching.hint_level ?? 0;
        return (
          <span
            className="badge hint-badge"
            title={HINT_LABELS[level] ?? "苏格拉底提示级别"}
          >
            {teaching.socratic_exited ? "已退出苏格拉底 · 完整解释" : `提示级别 ${level}`}
          </span>
        );
      })()}
      {answerBlocks.length > 0 ? (
        <ul className="claim-list" aria-label="回答要点">
          {answerBlocks.map((claim) => (
            <li key={claim.claim_id} className="claim-block">
              <div className="claim-head">
                <span className="claim-text">{claim.text}</span>
                <span
                  className={`badge support-badge support-${claim.support}`}
                  title="确定性支持度（spec 12.1）"
                >
                  {SUPPORT_LABELS[claim.support] ?? claim.support}
                </span>
              </div>
              <ClaimEvidence
                claim={claim}
                citations={citations}
                onOpenAnchor={onOpenAnchor}
              />
            </li>
          ))}
        </ul>
      ) : (
        <p className="study-text">{String(content.text ?? "")}</p>
      )}
      {answerBlocks.length === 0 ? (
        <EvidenceCards citations={citations} onOpenAnchor={onOpenAnchor} />
      ) : null}
    </li>
  );
}

/** 阅读页右栏会话面板（M11/EX3）。流式状态是临时的，会话与消息以服务端为准。 */
export function StudyPanel({ documentId, document, onOpenAnchor }: Props) {
  const navigate = useNavigate();
  const anchor = useReaderStore((state) => state.anchor);
  const [query, setQuery] = useState("");
  const [discussionBusy, setDiscussionBusy] = useState(false);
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
  const [mode, setMode] = useState<"locate" | "close_read" | "socratic">("locate");

  const studyAnchor = useMemo(() => {
    if (!document || !anchor) {
      return null;
    }
    return buildAnchor(document, anchor.sectionId, anchor.blockId, anchor.start, anchor.end);
  }, [document, anchor]);

  const sessionQuery = useStudySession(studyAnchor, mode);
  const sessionId = sessionQuery.data?.id ?? null;
  const messagesQuery = useStudyMessages(sessionId);
  const createRun = useCreateStudyRun();
  const cancelRun = useCancelStudyRun();
  const resumeRun = useResumeStudyRun();
  const generalDiscussionRun = useGeneralDiscussionRun();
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
      { session_id: sessionId, query: text, mode, anchor: studyAnchor },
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

  // M21：failed 终态按该 Run 的 request 在同一会话新建 Run（spec 15.6）。
  const lastRunRequest = useMemo(() => {
    const request = activeRunQuery.data?.request as
      | {
          query?: unknown;
          mode?: unknown;
          anchor?: StudyAnchorBody | null;
          scope?: BookScope | null;
          client_context?: Record<string, unknown> | null;
        }
      | null
      | undefined;
    if (!request || typeof request.query !== "string") {
      return null;
    }
    return {
      query: request.query,
      mode: typeof request.mode === "string" ? request.mode : mode,
      anchor: request.anchor ?? null,
      scope: request.scope ?? null,
      client_context: request.client_context ?? undefined,
    };
  }, [activeRunQuery.data?.request, mode]);

  const onRetry = useCallback(() => {
    if (!sessionId || !lastRunRequest) {
      return;
    }
    setRunError(null);
    setEvents([]);
    setStreamError(false);
    setPolledTerminal(null);
    setInterrupt(null);
    setInterruptError(null);
    createRun.mutate(
      {
        session_id: sessionId,
        query: lastRunRequest.query,
        mode: lastRunRequest.mode,
        anchor: lastRunRequest.anchor,
        ...(lastRunRequest.scope ? { scope: lastRunRequest.scope } : {}),
        ...(lastRunRequest.client_context
          ? { client_context: lastRunRequest.client_context }
          : {}),
      },
      {
        onSuccess: (created) => {
          if (created) {
            setActiveRunId(created.run_id);
          }
        },
        onError: (error) => setRunError(errorText(error)),
      },
    );
  }, [sessionId, lastRunRequest, createRun]);

  const messages = messagesQuery.data ?? [];
  const runResults = activeRunId ? resultMessagesFor(messages, activeRunId) : [];
  const lastResult = runResults.length > 0 ? runResults[runResults.length - 1] : null;
  const lastResultContent = (lastResult?.content ?? {}) as {
    answer_status?: unknown;
    needs_user_input?: unknown;
    error_code?: unknown;
  };
  const resultStatus =
    typeof lastResultContent.answer_status === "string"
      ? lastResultContent.answer_status
      : aggregate.answerStatus;
  const refusedRunId =
    activeRunId && runTerminal && aggregate.status === "completed"
      ? resultStatus === "insufficient_evidence" ||
        (resultStatus === "needs_user_input" &&
          lastResultContent.needs_user_input === true &&
          lastResultContent.error_code === "NO_EVIDENCE")
        ? activeRunId
        : null
      : null;
  const refusedQuery = useMemo(() => {
    if (!refusedRunId) {
      return "";
    }
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const message = messages[i];
      if (message.run_id === refusedRunId && message.role === "user") {
        return String((message.content as { text?: unknown }).text ?? "");
      }
    }
    return "";
  }, [messages, refusedRunId]);

  const startNewRun = useCallback(
    (
      body: {
        query: string;
        client_context?: Record<string, unknown>;
      },
    ) => {
      if (!sessionId || !studyAnchor) {
        return;
      }
      setRunError(null);
      setEvents([]);
      setStreamError(false);
      setPolledTerminal(null);
      setInterrupt(null);
      setInterruptError(null);
      createRun.mutate(
        {
          session_id: sessionId,
          query: body.query,
          mode,
          anchor: studyAnchor,
          ...(body.client_context ? { client_context: body.client_context } : {}),
        },
        {
          onSuccess: (created) => {
            if (created) {
              setActiveRunId(created.run_id);
            }
          },
          onError: (error) => setRunError(errorText(error)),
        },
      );
    },
    [sessionId, studyAnchor, createRun, mode],
  );

  const onExpandRetrieval = useCallback(() => {
    if (refusedQuery) {
      startNewRun({ query: refusedQuery, client_context: { expand_retrieval: true } });
    }
  }, [refusedQuery, startNewRun]);

  const onGeneralDiscussion = useCallback(() => {
    if (!refusedRunId) {
      return;
    }
    setDiscussionBusy(true);
    setRunError(null);
    generalDiscussionRun.mutate(refusedRunId, {
      onSuccess: (created) => {
        setDiscussionBusy(false);
        if (created) {
          setEvents([]);
          setStreamError(false);
          setPolledTerminal(null);
          setActiveRunId(created.run_id);
        }
      },
      onError: (error) => {
        setDiscussionBusy(false);
        setRunError(errorText(error));
      },
    });
  }, [refusedRunId, generalDiscussionRun]);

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

      {streamError && pending ? (
        <div className="study-run-status" role="status">
          <span>实时连接中断，正在轮询状态…</span>
          <button type="button" className="button" onClick={() => setStreamError(false)}>
            重新连接
          </button>
        </div>
      ) : null}
      {streamError && runQuery.error ? (
        <p className="error" role="alert">
          无法获取运行状态：{errorText(runQuery.error)}
          <button
            type="button"
            className="button"
            onClick={() => {
              void runQuery.refetch();
              setStreamError(false);
            }}
          >
            重试连接
          </button>
        </p>
      ) : null}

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

      {refusedRunId ? (
        <section className="study-refusal-card" aria-label="拒答卡">
          <p className="study-refusal-title">未在当前书库中找到足够依据。</p>
          <div className="study-refusal-actions">
            <button
              type="button"
              className="button"
              disabled={!refusedQuery || discussionBusy}
              onClick={onExpandRetrieval}
            >
              扩大检索
            </button>
            <button type="button" className="button" onClick={() => navigate("/library")}>
              更换书籍
            </button>
            <button
              type="button"
              className="button"
              disabled={discussionBusy}
              onClick={onGeneralDiscussion}
            >
              转为一般性讨论
            </button>
          </div>
        </section>
      ) : null}

      {runTerminal ? (
        <div className={`study-run-status status-${aggregate.status}`} role="status">
          {aggregate.status === "cancelled" ? <span>已取消。</span> : null}
          {aggregate.status === "failed" ? (
            <>
              <span>失败：{aggregate.errorCode ?? "未知错误"}</span>
              <button
                type="button"
                className="button"
                disabled={!lastRunRequest || pending}
                onClick={onRetry}
              >
                重试
              </button>
            </>
          ) : null}
          {aggregate.status === "completed" && runResults.length === 0 ? (
            <span>已完成。</span>
          ) : null}
          {activeRunId ? (
            <Link className="link-button" to={`/runs/${activeRunId}`}>
              查看轨迹
            </Link>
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

      <div className="study-mode-row" aria-label="教学模式">
        {(["locate", "close_read", "socratic"] as const).map((item) => (
          <button
            key={item}
            type="button"
            className={`chip ${mode === item ? "chip-active" : ""}`}
            aria-pressed={mode === item}
            disabled={pending}
            onClick={() => {
              setMode(item);
              setEvents([]);
              setInterrupt(null);
              setActiveRunId(null);
            }}
          >
            {MODE_LABELS[item]}
          </button>
        ))}
        {mode === "socratic" ? (
          <button
            type="button"
            className="link-button"
            disabled={pending || !anchor || !sessionId}
            onClick={() => {
              setMode("socratic");
              if (sessionId && studyAnchor) {
                const text = "请直接解释当前段落";
                setRunError(null);
                setEvents([]);
                setStreamError(false);
                setPolledTerminal(null);
                setInterrupt(null);
                createRun.mutate(
                  { session_id: sessionId, query: text, mode: "socratic", anchor: studyAnchor },
                  {
                    onSuccess: (created) => {
                      if (created) {
                        setActiveRunId(created.run_id);
                      }
                    },
                    onError: (error) => setRunError(errorText(error)),
                  },
                );
              }
            }}
          >
            退出苏格拉底（直接解释）
          </button>
        ) : null}
      </div>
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
