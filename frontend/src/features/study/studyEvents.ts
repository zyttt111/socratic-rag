/** M11 会话流式事件的纯函数：sequence 去重/排序与事件→展示状态归约。 */

import type { StudyMessage } from "../../api/types";

export interface StudyEventEnvelope {
  run_id: string;
  sequence: number;
  event_type: string;
  created_at?: string | null;
  payload?: Record<string, unknown>;
}

interface EventSourceLike {
  addEventListener(type: string, listener: (event: MessageEvent) => void): void;
  close(): void;
  onerror: ((event: Event) => void) | null;
}

let eventSourceFactory: ((url: string) => EventSourceLike) | null = null;

/** 测试注入：替代全局 EventSource（jsdom 没有实现）。 */
export function setEventSourceFactory(factory: ((url: string) => EventSourceLike) | null): void {
  eventSourceFactory = factory;
}

export interface ToolState {
  name: string;
  step?: number;
  ok?: boolean;
  code?: string;
  elapsed_ms?: number;
}

/** 按 `sequence` 去重并升序排列（spec 14.6：前端依据 sequence 去重和排序）。 */
export function mergeEvents(
  seen: StudyEventEnvelope[],
  incoming: StudyEventEnvelope,
): StudyEventEnvelope[] {
  if (seen.some((event) => event.sequence === incoming.sequence)) {
    return seen;
  }
  return [...seen, incoming].sort((a, b) => a.sequence - b.sequence);
}

export function maxSequence(events: StudyEventEnvelope[]): number | null {
  return events.length === 0 ? null : events[events.length - 1].sequence;
}

export interface RunAggregate {
  status: "streaming" | "completed" | "failed" | "cancelled";
  tools: ToolState[];
  evidenceSpanIds: string[];
  errorCode: string | null;
  answerStatus: string | null;
  awaiting: boolean;
  awaitingKind: "ask_user" | "await_confirmation" | null;
  memoryProposalId: string | null;
  memoryType: string | null;
}

export const INITIAL_AGGREGATE: RunAggregate = {
  status: "streaming",
  tools: [],
  evidenceSpanIds: [],
  errorCode: null,
  answerStatus: null,
  awaiting: false,
  awaitingKind: null,
  memoryProposalId: null,
  memoryType: null,
};

/** 把事件序列归约成面板展示状态（工具阶段、证据、终态）。 */
export function aggregateEvents(events: StudyEventEnvelope[]): RunAggregate {
  let aggregate: RunAggregate = {
    ...INITIAL_AGGREGATE,
    tools: [],
    evidenceSpanIds: [],
  };
  for (const event of events) {
    const payload = event.payload ?? {};
    if (event.event_type === "tool.started") {
      aggregate = {
        ...aggregate,
        tools: [
          ...aggregate.tools,
          {
            name: String(payload.name ?? ""),
            ...(typeof payload.step === "number" ? { step: payload.step } : {}),
          },
        ],
      };
    } else if (event.event_type === "tool.finished") {
      const finished = {
        name: String(payload.name ?? ""),
        ...(typeof payload.step === "number" ? { step: payload.step } : {}),
        ok: payload.ok === true,
        code: typeof payload.code === "string" ? payload.code : undefined,
        elapsed_ms: typeof payload.elapsed_ms === "number" ? payload.elapsed_ms : undefined,
      };
      const tools = [...aggregate.tools];
      // 回填最近一个同名且未完成的 tool.started
      let index = -1;
      for (let i = tools.length - 1; i >= 0; i -= 1) {
        if (tools[i].name === finished.name && tools[i].ok === undefined) {
          index = i;
          break;
        }
      }
      if (index >= 0) {
        tools[index] = { ...tools[index], ...finished };
      } else {
        tools.push(finished);
      }
      aggregate = { ...aggregate, tools };
    } else if (event.event_type === "evidence.collected") {
      const spanIds = Array.isArray(payload.span_ids)
        ? payload.span_ids.filter((item): item is string => typeof item === "string")
        : [];
      aggregate = {
        ...aggregate,
        evidenceSpanIds: Array.from(new Set([...aggregate.evidenceSpanIds, ...spanIds])),
      };
    } else if (event.event_type === "memory.proposed") {
      aggregate = {
        ...aggregate,
        memoryProposalId:
          typeof payload.proposal_id === "string" ? payload.proposal_id : aggregate.memoryProposalId,
        memoryType: typeof payload.memory_type === "string" ? payload.memory_type : aggregate.memoryType,
      };
    } else if (event.event_type === "run.awaiting_confirmation") {
      aggregate = {
        ...aggregate,
        awaiting: true,
        awaitingKind: payload.kind === "ask_user" ? "ask_user" : "await_confirmation",
        memoryProposalId:
          typeof payload.proposal_id === "string" ? payload.proposal_id : aggregate.memoryProposalId,
      };
    } else if (event.event_type === "run.resumed") {
      aggregate = {
        ...aggregate,
        awaiting: false,
        awaitingKind: null,
      };
    } else if (event.event_type === "run.completed") {
      aggregate = {
        ...aggregate,
        status: "completed",
        awaiting: false,
        awaitingKind: null,
        errorCode: null,
        answerStatus: typeof payload.answer_status === "string" ? payload.answer_status : null,
      };
    } else if (event.event_type === "run.failed") {
      aggregate = {
        ...aggregate,
        status: "failed",
        errorCode: typeof payload.error_code === "string" ? payload.error_code : null,
      };
    } else if (event.event_type === "run.cancelled") {
      aggregate = { ...aggregate, status: "cancelled" };
    }
  }
  return aggregate;
}

const EVENT_TYPES = [
  "run.started",
  "run.status_changed",
  "run.resumed",
  "model.started",
  "model.completed",
  "tool.started",
  "tool.finished",
  "evidence.collected",
  "answer.validation_failed",
  "answer.ready",
  "memory.proposed",
  "run.awaiting_confirmation",
  "run.completed",
  "run.failed",
  "run.cancelled",
] as const;

export const TERMINAL_EVENT_TYPES = new Set<string>([
  "run.completed",
  "run.failed",
  "run.cancelled",
]);

export function parseEnvelope(raw: string): StudyEventEnvelope | null {
  try {
    const value = JSON.parse(raw) as StudyEventEnvelope;
    if (
      typeof value.sequence !== "number" ||
      typeof value.event_type !== "string" ||
      typeof value.run_id !== "string"
    ) {
      return null;
    }
    return value;
  } catch {
    return null;
  }
}

export function isTerminalRunStatus(status: string): boolean {
  return status === "completed" || status === "failed" || status === "cancelled";
}

/** 找到 `run_id` 对应的助手/系统结果消息（按 ordinal 排序后的最后一条）。 */
export function resultMessagesFor(messages: StudyMessage[], runId: string): StudyMessage[] {
  return messages.filter((message) => message.run_id === runId && message.role !== "user");
}

export function subscribeRunEvents(
  eventsUrl: string,
  options: {
    afterSequence: number | null;
    onEvent: (event: StudyEventEnvelope) => void;
    onError: () => void;
  },
): () => void {
  const url = options.afterSequence !== null
    ? `${eventsUrl}?after_sequence=${options.afterSequence}`
    : eventsUrl;
  const source = eventSourceFactory
    ? eventSourceFactory(url)
    : (new EventSource(url) as unknown as EventSourceLike);
  for (const type of EVENT_TYPES) {
    source.addEventListener(type, (message) => {
      const data = message.data;
      if (typeof data !== "string") {
        return;
      }
      const envelope = parseEnvelope(data);
      if (envelope) {
        options.onEvent(envelope);
      }
    });
  }
  source.onerror = () => options.onError();
  return () => source.close();
}
