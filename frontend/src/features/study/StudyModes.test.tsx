import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { installApiMock, type Route } from "../../test/apiMock";
import { makeBlock, makeDocument, makeToc, makeWork } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { AppRoutes } from "../../App";
import { resetReaderStore } from "../reader/readerStore";
import { setEventSourceFactory } from "./studyEvents";
import type { StudyEventEnvelope } from "./studyEvents";

const DOC = "doc1";
const SESSION_ID = "session_test";
const RUN_ID = "run_test";

class FakeEventSource {
  listeners = new Map<string, ((event: MessageEvent) => void)[]>();
  onerror: ((event: Event) => void) | null = null;
  closed = false;
  constructor(public url: string) {
    sources.push(this);
  }
  addEventListener(type: string, listener: (event: MessageEvent) => void) {
    const existing = this.listeners.get(type) ?? [];
    existing.push(listener);
    this.listeners.set(type, existing);
  }
  close() {
    this.closed = true;
  }
  emit(event: StudyEventEnvelope) {
    const listeners = this.listeners.get(event.event_type) ?? [];
    for (const listener of listeners) {
      listener({ data: JSON.stringify(event) } as MessageEvent);
    }
  }
}

let sources: FakeEventSource[] = [];

function sessionPayload(extra: Record<string, unknown> = {}) {
  return {
    id: SESSION_ID,
    mode: "locate",
    anchor: null,
    scope: { document_ids: [DOC], work_ids: [], author_keys: [], section_id: null, source_roles: [] },
    requested_authors: [],
    active_run_id: null,
    message_count: 0,
    created_at: "2026-12-16T00:00:00Z",
    updated_at: "2026-12-16T00:00:00Z",
    ...extra,
  };
}

function baseRoutes(overrides: Route[] = []): Route[] {
  const routes: Route[] = [
    { method: "GET", path: `/api/v1/documents/${DOC}`, handler: makeDocument() },
    { method: "GET", path: `/api/v1/documents/${DOC}/toc`, handler: { document_id: DOC, toc_source: "nav", nodes: makeToc() } },
    { method: "GET", path: `/api/v1/documents/${DOC}/position`, handler: { status: 204, body: null } },
    {
      method: "GET",
      path: `/api/v1/documents/${DOC}/sections/s1/blocks`,
      handler: {
        document_id: DOC,
        section_id: "s1",
        section_title: "第一章",
        items: [makeBlock("b1", "第一段文字内容", { reading_order: 0 })],
        next_cursor: null,
      },
    },
    { method: "GET", path: "/api/v1/notes", handler: { items: [], total: 0 } },
    { method: "PUT", path: `/api/v1/documents/${DOC}/position`, handler: { ok: true } },
    { method: "POST", path: "/api/v1/study/sessions", handler: sessionPayload() },
    {
      method: "GET",
      path: `/api/v1/study/sessions/${SESSION_ID}/messages`,
      handler: { session_id: SESSION_ID, items: [], total: 0 },
    },
    {
      method: "POST",
      path: "/api/v1/study/runs",
      handler: { run_id: RUN_ID, session_id: SESSION_ID, status: "pending", events_url: `/api/v1/study/runs/${RUN_ID}/events` },
    },
    ...overrides,
  ];
  return routes;
}

function replaceRoute(routes: Route[], route: Route): Route[] {
  if (!routes.some((item) => item.method === route.method && item.path === route.path)) {
    return [...routes, route];
  }
  return routes.map((item) =>
    item.method === route.method && item.path === route.path ? route : item,
  );
}

async function openStudyTabAndClickBlock() {
  const user = userEvent.setup();
  await screen.findByText("第一段文字内容");
  await user.click(screen.getByText("第一段文字内容"));
  await user.click(screen.getByRole("tab", { name: "会话" }));
  await screen.findByRole("button", { name: "发送" });
}

beforeEach(() => {
  sources = [];
  setEventSourceFactory((url) => new FakeEventSource(url) as unknown as EventSource);
});

afterEach(() => {
  setEventSourceFactory(null);
  resetReaderStore();
  window.sessionStorage.clear();
  vi.restoreAllMocks();
});

describe("StudyPanel M14 教学模式", () => {
  it("switches study mode and creates a close_read/close_read session and run", async () => {
    let lastSessionBody: unknown = null;
    let lastRunBody: unknown = null;
    const routes = replaceRoute(
      baseRoutes(),
      {
        method: "POST",
        path: "/api/v1/study/sessions",
        handler: (call) => {
          lastSessionBody = call.body;
          return sessionPayload({ mode: "close_read" });
        },
      },
    );
    installApiMock(
      replaceRoute(routes, {
        method: "POST",
        path: "/api/v1/study/runs",
        handler: (call) => {
          lastRunBody = call.body;
          return { run_id: RUN_ID, session_id: SESSION_ID, status: "pending", events_url: `/api/v1/study/runs/${RUN_ID}/events` };
        },
      }),
    );
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "逐句精读" }));
    await waitFor(() =>
      expect((lastSessionBody as { mode?: string } | null)?.mode).toBe("close_read"),
    );
    await user.type(screen.getByPlaceholderText("就当前段落提问…"), "逐句解释这段");
    await user.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() =>
      expect((lastRunBody as { mode?: string } | null)?.mode).toBe("close_read"),
    );
  });

  it("renders socratic hint level badge and triggers exit with direct explanation request", async () => {
    let runCalls = 0;
    const routes = replaceRoute(
      baseRoutes([
        {
          method: "POST",
          path: "/api/v1/study/sessions",
          handler: sessionPayload({ mode: "socratic" }),
        },
      ]),
      {
        method: "GET",
        path: `/api/v1/study/sessions/${SESSION_ID}/messages`,
        handler: {
          session_id: SESSION_ID,
          total: 1,
          items: [
            {
              id: "m1",
              session_id: SESSION_ID,
              run_id: "run_old",
              ordinal: 1,
              role: "assistant",
              content: {
                text: "你觉得影子代表什么？",
                validated: true,
                draft: false,
                answer_status: "answered",
                answer_blocks: [],
                teaching: { mode: "socratic", hint_level: 0, next_hint_level: 1, socratic_exited: false },
              },
              anchor: null,
              citations: [],
              origin: "assistant",
              created_at: null,
            },
          ],
        },
      },
    );
    installApiMock(
      replaceRoute(routes, {
        method: "POST",
        path: "/api/v1/study/runs",
        handler: () => {
          runCalls += 1;
          return { run_id: RUN_ID, session_id: SESSION_ID, status: "pending", events_url: `/api/v1/study/runs/${RUN_ID}/events` };
        },
      }),
    );
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "苏格拉底" }));
    expect(await screen.findByText("提示级别 0")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "退出苏格拉底（直接解释）" }));
    await waitFor(() => expect(runCalls).toBe(1));
  });
});

describe("StudyPage 跨作者对比", () => {
  const COMPARE_SESSION_ID = "session_compare";

  function compareRoutes(extra: Route[] = []): Route[] {
    return [
      {
        method: "GET",
        path: "/api/v1/works",
        handler: {
          items: [
            makeWork({ id: "w1", title: "理想国", author: "柏拉图", author_key: "plato" }),
            makeWork({ id: "w2", title: "庄子", author: "庄子", author_key: "zhuangzi" }),
          ],
          next_cursor: null,
        },
      },
      {
        method: "POST",
        path: "/api/v1/study/sessions",
        handler: sessionPayload({ id: COMPARE_SESSION_ID, mode: "compare", anchor: null }),
      },
      {
        method: "GET",
        path: `/api/v1/study/sessions/${COMPARE_SESSION_ID}/messages`,
        handler: { session_id: COMPARE_SESSION_ID, items: [], total: 0 },
      },
      {
        method: "POST",
        path: "/api/v1/study/runs",
        handler: { run_id: RUN_ID, session_id: COMPARE_SESSION_ID, status: "pending", events_url: `/api/v1/study/runs/${RUN_ID}/events` },
      },
      ...extra,
    ];
  }

  it("selects authors, creates a compare run with author_keys scope", async () => {
    let lastRunBody: unknown = null;
    const routes = replaceRoute(compareRoutes(), {
      method: "POST",
      path: "/api/v1/study/runs",
      handler: (call) => {
        lastRunBody = call.body;
        return { run_id: RUN_ID, session_id: COMPARE_SESSION_ID, status: "pending", events_url: `/api/v1/study/runs/${RUN_ID}/events` };
      },
    });
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, "/study");
    expect(await screen.findByText("柏拉图")).toBeTruthy();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "柏拉图" }));
    await user.click(screen.getByRole("button", { name: "庄子" }));
    await screen.findByPlaceholderText("例如：柏拉图与庄子如何理解本体论？区别在哪？");
    await user.type(
      screen.getByPlaceholderText("例如：柏拉图与庄子如何理解本体论？区别在哪？"),
      "柏拉图与庄子如何理解表象？",
    );
    await user.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => {
      const body = lastRunBody as { mode?: string; scope?: { author_keys?: string[] } } | null;
      expect(body?.mode).toBe("compare");
      expect(body?.scope?.author_keys).toEqual(["plato", "zhuangzi"]);
    });
  });

  it("renders compare synthesis claim with author badges and missing author notice", async () => {
    const routes = replaceRoute(compareRoutes(), {
      method: "GET",
      path: `/api/v1/study/sessions/${COMPARE_SESSION_ID}/messages`,
      handler: {
        session_id: COMPARE_SESSION_ID,
        total: 1,
        items: [
          {
            id: "m1",
            session_id: COMPARE_SESSION_ID,
            run_id: RUN_ID,
            ordinal: 1,
            role: "assistant",
            content: {
              text: "回答",
              validated: true,
              draft: false,
              answer_status: "answered",
              discussion_mode: false,
              disclaimer: null,
              teaching: {
                mode: "compare",
                requested_authors: ["plato", "zhuangzi", "missing_author"],
                missing_authors: ["missing_author"],
              },
              answer_blocks: [
                {
                  claim_id: "claim_1",
                  text: "柏拉图用洞穴比喻区分可见世界与理念世界。",
                  claim_type: "textual_fact",
                  frame: "per_author",
                  author_key: "plato",
                  evidence_span_ids: ["span_1"],
                  citation_ids: ["cit_1"],
                  support: "direct_text",
                },
                {
                  claim_id: "claim_2",
                  text: "二者都以影像隐喻感官世界的局限。",
                  claim_type: "ai_interpretation",
                  frame: "synthesis",
                  author_key: null,
                  evidence_span_ids: ["span_1"],
                  citation_ids: ["cit_1"],
                  support: "synthesis",
                },
              ],
            },
            anchor: null,
            citations: [
              {
                span_id: "span_1",
                document_id: DOC,
                author_key: "plato",
                work_title: "理想国",
                section_path: ["第七卷"],
                block_id: "b1",
                start: 0,
                end: 4,
                exact_text: "洞穴原文",
                source_role: "primary_text",
              },
            ],
            origin: "assistant",
            created_at: null,
          },
        ],
      },
    });
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, "/study");
    expect(await screen.findByText("柏拉图")).toBeTruthy();
    await userEvent.setup().click(screen.getByRole("button", { name: "柏拉图" }));
    expect(await screen.findByText("柏拉图用洞穴比喻区分可见世界与理念世界。")).toBeTruthy();
    expect(screen.getByText("AI 综合")).toBeTruthy();
    expect(screen.getByText("原文直证")).toBeTruthy();
    expect(screen.getByText("缺失作者：missing_author")).toBeTruthy();
    expect(screen.getAllByText("洞穴原文").length).toBeGreaterThan(0);
  });

  it("shows author-selection hint when no authors selected", async () => {
    installApiMock(compareRoutes());
    renderWithProviders(<AppRoutes />, "/study");
    expect(await screen.findByText("柏拉图")).toBeTruthy();
    expect(screen.getByPlaceholderText("先选择至少一位作者")).toBeTruthy();
  });
});
