import { useCallback, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";

import { api, errorText } from "../../api/client";
import {
  useCancelStudyRun,
  useCompareStudySession,
  useCreateStudyRun,
  useGeneralDiscussionRun,
  useResumeStudyRun,
  useStudyMessages,
  useStudyRun,
  useStudyRunPolling,
  useWorks,
} from "../../api/queries";
import type {
  Block,
  BookScope,
  StudyAnswerBlock,
  StudyInterrupt,
  StudyMessage,
  StudyTeaching,
  SupportLevel,
} from "../../api/types";
import type { StudyAnchorBody } from "../../api/queries";
import { StudyInterruptCard } from "./StudyInterruptCard";
import {
  aggregateEvents,
  isTerminalRunStatus,
  maxSequence,
  mergeEvents,
  subscribeRunEvents,
} from "./studyEvents";
import type { StudyEventEnvelope } from "./studyEvents";
import { useEffect, useRef } from "react";

const SUPPORT_LABELS: Record<SupportLevel, string> = {
  direct_text: "原文直证",
  commentary: "注释依据",
  anchored_interpretation: "有证据的 AI 解释",
  interpretation: "AI 解释",
  synthesis: "AI 综合",
  open_question: "待定问题",
  no_text_basis: "无原文依据",
};

const COMPARE_AUTHOR_KEY = "compare-authors";

function selectedAuthors(): string[] {
  try {
    const raw = window.sessionStorage.getItem(COMPARE_AUTHOR_KEY);
    return raw ? (JSON.parse(raw) as string[]) : [];
  } catch {
    return [];
  }
}

function saveAuthors(keys: string[]) {
  try {
    window.sessionStorage.setItem(COMPARE_AUTHOR_KEY, JSON.stringify(keys));
  } catch {
    // 存储不可用时只影响刷新恢复。
  }
}

function asTeaching(value: unknown): StudyTeaching | null {
  if (typeof value !== "object" || value === null) {
    return null;
  }
  const record = value as { mode?: unknown };
  return typeof record.mode === "string" ? (value as StudyTeaching) : null;
}

function MessageView({
  message,
  openEvidence,
}: {
  message: StudyMessage;
  openEvidence: (blockId: string, start: number, end: number) => void;
}) {
  const content = message.content as {
    text?: unknown;
    validated?: unknown;
    discussion_mode?: unknown;
    disclaimer?: unknown;
    answer_blocks?: unknown;
    teaching?: unknown;
    message?: unknown;
    error_code?: unknown;
    status?: unknown;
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
        <span className="badge badge-stale">
          {content.status === "cancelled" ? "已取消" : "未完成"}
        </span>
        <p className="study-text">
          {String(content.message ?? "")}
          {typeof content.error_code === "string" ? `（${content.error_code}）` : ""}
        </p>
      </li>
    );
  }
  const validated = content.validated === true;
  const discussionMode = content.discussion_mode === true;
  const blocks =
    validated && Array.isArray(content.answer_blocks)
      ? (content.answer_blocks as StudyAnswerBlock[])
      : [];
  const teaching = asTeaching(content.teaching);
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
      <span className="badge badge-origin origin-ai">{validated ? "AI 回答" : "AI 草稿"}</span>
      {teaching?.mode === "compare" && (teaching.missing_authors?.length ?? 0) > 0 ? (
        <span className="badge badge-stale">
          缺失作者：{(teaching.missing_authors ?? []).join("、")}
        </span>
      ) : null}
      {blocks.length > 0 ? (
        <ul className="claim-list" aria-label="回答要点">
          {blocks.map((claim) => (
            <li key={claim.claim_id} className="claim-block">
              <div className="claim-head">
                {claim.author_key ? <span className="badge">{claim.author_key}</span> : null}
                <span className="claim-text">{claim.text}</span>
                <span className={`badge support-badge support-${claim.support}`}>
                  {SUPPORT_LABELS[claim.support] ?? claim.support}
                </span>
              </div>
              <ul className="evidence-card-list">
                {claim.evidence_span_ids
                  .map((spanId) => citations.find((item) => item.span_id === spanId))
                  .filter((item): item is NonNullable<typeof item> => item !== undefined)
                  .map((item) => (
                    <li key={item.span_id} className="evidence-card">
                      <blockquote className="evidence-quote">{item.exact_text}</blockquote>
                      <div className="evidence-meta">
                        <span className="evidence-work">{item.work_title || "未知作品"}</span>
                        <button
                          type="button"
                          className="link-button"
                          onClick={() => openEvidence(item.block_id, item.start, item.end)}
                        >
                          跳回原文
                        </button>
                      </div>
                    </li>
                  ))}
              </ul>
            </li>
          ))}
        </ul>
      ) : (
        <p className="study-text">{String(content.text ?? "")}</p>
      )}
    </li>
  );
}

/** 跨作者对比页（`/study`，spec 15.3.1）：不选书、按作者分组展示、缺失作者明确列出。 */
export default function StudyPage() {
  const navigate = useNavigate();
  const worksQuery = useWorks();
  const works = worksQuery.data?.works ?? [];
  const authors = useMemo(() => {
    const seen = new Map<string, { author_key: string; author_name: string }>();
    for (const work of works) {
      const key = work.author_key ?? "";
      if (!key) {
        continue;
      }
      if (!seen.has(key)) {
        seen.set(key, { author_key: key, author_name: work.author ?? key });
      }
    }
    return [...seen.values()].sort((a, b) =>
      a.author_name.localeCompare(b.author_name, "zh"),
    );
  }, [works]);

  const [selected, setSelected] = useState<string[]>(() => selectedAuthors());
  const [query, setQuery] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const [events, setEvents] = useState<StudyEventEnvelope[]>([]);
  const [streamError, setStreamError] = useState(false);
  const [polledTerminal, setPolledTerminal] = useState<"completed" | "failed" | "cancelled" | null>(
    null,
  );
  const [interrupt, setInterrupt] = useState<StudyInterrupt | null>(null);
  const [resuming, setResuming] = useState(false);
  const [discussionBusy, setDiscussionBusy] = useState(false);
  const [reconnectToken, setReconnectToken] = useState(0);

  const sessionQuery = useCompareStudySession(selected);
  const sessionId = sessionQuery.data?.id ?? null;
  const messagesQuery = useStudyMessages(sessionId);
  const createRun = useCreateStudyRun();
  const resumeRun = useResumeStudyRun();
  const cancelRun = useCancelStudyRun();
  const discussionRun = useGeneralDiscussionRun();
  const activeRunQuery = useStudyRun(activeRunId, activeRunId !== null);
  const runQuery = useStudyRunPolling(activeRunId, streamError);
  const messagesRefetch = messagesQuery.refetch;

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
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeRunId, reconnectToken, streamError]);

  useEffect(() => {
    if (!streamError || !activeRunId) {
      return;
    }
    const status = runQuery.data?.status;
    if (status && isTerminalRunStatus(status)) {
      setStreamError(false);
      setPolledTerminal(status as "completed" | "failed" | "cancelled");
      setReconnectToken((value) => value + 1);
      void messagesRefetch();
    }
  }, [streamError, activeRunId, runQuery.data?.status, messagesRefetch]);

  useEffect(() => {
    const data = activeRunQuery.data;
    if (data && data.status === "awaiting_confirmation" && data.interrupt) {
      setInterrupt(data.interrupt);
    }
    if (data && isTerminalRunStatus(data.status)) {
      setInterrupt(null);
    }
  }, [activeRunQuery.data]);

  const aggregate = useMemo(() => {
    if (polledTerminal && events.length === 0) {
      return { ...aggregateEvents([]), status: polledTerminal };
    }
    return aggregateEvents(events);
  }, [events, polledTerminal]);
  const awaiting = aggregate.awaiting || interrupt !== null;
  const pending = activeRunId !== null && aggregate.status === "streaming" && !awaiting;
  const runTerminal = aggregate.status !== "streaming" && !awaiting;

  const wasTerminal = useRef(false);
  useEffect(() => {
    if (activeRunId && runTerminal) {
      if (!wasTerminal.current) {
        wasTerminal.current = true;
        void messagesRefetch();
      }
    } else {
      wasTerminal.current = false;
    }
  }, [activeRunId, runTerminal, messagesRefetch]);

  const toggleAuthor = (key: string) => {
    const next = selected.includes(key)
      ? selected.filter((item) => item !== key)
      : [...selected, key];
    setSelected(next);
    saveAuthors(next);
    setActiveRunId(null);
    setEvents([]);
    setInterrupt(null);
  };

  const onSubmit = useCallback(() => {
    const text = query.trim();
    if (!text || !sessionId || selected.length === 0) {
      return;
    }
    setError(null);
    setEvents([]);
    setStreamError(false);
    setInterrupt(null);
    createRun.mutate(
      {
        session_id: sessionId,
        query: text,
        mode: "compare",
        anchor: null,
        scope: { document_ids: [], work_ids: [], author_keys: selected, section_id: null, source_roles: [] },
      },
      {
        onSuccess: (created) => {
          if (created) {
            setActiveRunId(created.run_id);
            setQuery("");
          }
        },
        onError: (err) => setError(errorText(err)),
      },
    );
  }, [query, sessionId, selected, createRun]);

  const onResume = useCallback(
    (body: Parameters<typeof resumeRun.mutate>[0]["body"]) => {
      if (!activeRunId) {
        return;
      }
      setResuming(true);
      resumeRun.mutate(
        { runId: activeRunId, body },
        {
          onSuccess: (updated) => {
            setResuming(false);
            setInterrupt(
              updated?.status === "awaiting_confirmation" ? updated.interrupt ?? null : null,
            );
            setReconnectToken((value) => value + 1);
            void messagesRefetch();
          },
          onError: (err) => {
            setResuming(false);
            setError(errorText(err));
          },
        },
      );
    },
    [activeRunId, resumeRun, messagesRefetch],
  );

  const openEvidence = useCallback(
    async (blockId: string, start: number, end: number) => {
      try {
        const block = await api.get<Block>(`/blocks/${blockId}`);
        if (!block) {
          throw new Error("目标段落不存在。");
        }
        navigate(
          `/read/${block.document_id}?section=${block.section_id}&block=${blockId}&start=${start}&end=${end}`,
        );
      } catch (err) {
        setError(`无法跳转到原文：${errorText(err)}`);
      }
    },
    [navigate],
  );

  const messages = messagesQuery.data ?? [];
  const finalPayload = (runQuery.data?.final_payload ?? null) as
    | Record<string, unknown>
    | null;
  const missingAuthors = (finalPayload?.missing_authors as string[] | undefined) ?? [];
  const payloadStatus = finalPayload?.status as string | undefined;
  const refusedRunId =
    activeRunId && runTerminal && payloadStatus === "insufficient_evidence"
      ? activeRunId
      : null;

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
      mode: typeof request.mode === "string" ? request.mode : "compare",
      anchor: request.anchor ?? null,
      scope: request.scope ?? null,
      client_context: request.client_context ?? undefined,
    };
  }, [activeRunQuery.data?.request]);

  const onRetry = useCallback(() => {
    if (!sessionId || !lastRunRequest) {
      return;
    }
    setError(null);
    setEvents([]);
    setStreamError(false);
    setPolledTerminal(null);
    setInterrupt(null);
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
        onError: (err) => setError(errorText(err)),
      },
    );
  }, [sessionId, lastRunRequest, createRun]);

  return (
    <main className="study-page">
      <div className="study-page-inner">
        <header className="page-header">
          <div>
            <h1>跨作者对比</h1>
            <p className="muted">选择作者后提问；答案按作者分组展示，缺失作者会明确列出。</p>
          </div>
        </header>
        <section aria-label="选择作者" className="compare-area">
          <h2 className="shelf-section-title">对比作者</h2>
          {worksQuery.isError ? (
            <p className="error" role="alert">
              无法读取作者列表：{errorText(worksQuery.error)}
            </p>
          ) : null}
          <div className="compare-authors">
            {worksQuery.isPending ? (
              <p className="muted">正在读取作者…</p>
            ) : authors.length === 0 ? (
              <p className="muted">书库中还没有可对比的作者。</p>
            ) : (
              authors.map((author) => {
                const active = selected.includes(author.author_key);
                return (
                  <button
                    key={author.author_key}
                    type="button"
                    className={`chip ${active ? "chip-active" : ""}`}
                    aria-pressed={active}
                    onClick={() => toggleAuthor(author.author_key)}
                  >
                    {author.author_name}
                  </button>
                );
              })
            )}
          </div>
          {sessionQuery.error ? (
            <p className="error" role="alert">
              无法打开对比会话：{errorText(sessionQuery.error)}
            </p>
          ) : null}
        </section>

        <ul className="study-message-list">
          {messages.map((message) => (
            <MessageView key={message.id} message={message} openEvidence={openEvidence} />
          ))}
        </ul>

        {awaiting && interrupt ? (
          <StudyInterruptCard
            interrupt={interrupt}
            memoryType={aggregate.memoryType}
            busy={resuming}
            error={null}
            onSubmit={onResume}
          />
        ) : null}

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
            <span>正在思考…</span>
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
            <button
              type="button"
              className="button"
              onClick={() => {
                if (activeRunId) {
                  cancelRun.mutate(activeRunId, {
                    onError: (err) => setError(errorText(err)),
                  });
                }
              }}
            >
              取消
            </button>
          </div>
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
            {aggregate.status === "completed" ? <span>已完成。</span> : null}
            {activeRunId ? (
              <Link className="link-button" to={`/runs/${activeRunId}`}>
                查看轨迹
              </Link>
            ) : null}
          </div>
        ) : null}

        {refusedRunId ? (
          <section className="study-refusal-card" aria-label="拒答卡">
            <p className="study-refusal-title">未在当前书库中找到足够依据。</p>
            <div className="study-refusal-actions">
              <button type="button" className="button" onClick={() => navigate("/library")}>
                更换书籍
              </button>
              <button
                type="button"
                className="button"
                disabled={discussionBusy}
                onClick={() => {
                  setDiscussionBusy(true);
                  discussionRun.mutate(refusedRunId, {
                    onSuccess: (created) => {
                      setDiscussionBusy(false);
                      if (created) {
                        setActiveRunId(created.run_id);
                        setEvents([]);
                        setStreamError(false);
                      }
                    },
                    onError: (err) => {
                      setDiscussionBusy(false);
                      setError(errorText(err));
                    },
                  });
                }}
              >
                转为一般性讨论
              </button>
            </div>
          </section>
        ) : null}

        {missingAuthors.length > 0 ? (
          <p className="compare-missing" role="status">
            当前书库没有作者：{missingAuthors.join("、")} 的作品，或未检索到相关段落。
          </p>
        ) : null}

        {error ? (
          <p className="error" role="alert">
            {error}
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
            placeholder={
              selected.length === 0
                ? "先选择至少一位作者"
                : "例如：柏拉图与庄子如何理解本体论？区别在哪？"
            }
            disabled={pending || selected.length === 0}
            onChange={(event) => setQuery(event.target.value)}
          />
          <button
            type="submit"
            className="button"
            disabled={pending || selected.length === 0 || query.trim().length === 0 || !sessionId}
          >
            发送
          </button>
        </form>
      </div>
    </main>
  );
}
