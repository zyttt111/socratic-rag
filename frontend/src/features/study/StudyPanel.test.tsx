import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { installApiMock, type Route } from "../../test/apiMock";
import { makeBlock, makeDocument, makeToc } from "../../test/fixtures";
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
  fail() {
    this.onerror?.(new Event("error"));
  }
}

let sources: FakeEventSource[] = [];

function envelope(
  sequence: number,
  eventType: string,
  payload: Record<string, unknown> = {},
): StudyEventEnvelope {
  return { run_id: RUN_ID, sequence, event_type: eventType, payload };
}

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
  vi.restoreAllMocks();
});

describe("StudyPanel", () => {
  it("restores messages from the server on mount", async () => {
    const routes = replaceRoute(
      baseRoutes([
        {
          method: "POST",
          path: "/api/v1/study/sessions",
          handler: sessionPayload({ message_count: 2, active_run_id: null }),
        },
      ]),
      {
        method: "GET",
        path: `/api/v1/study/sessions/${SESSION_ID}/messages`,
        handler: {
          session_id: SESSION_ID,
          total: 2,
          items: [
            {
              id: "m1",
              session_id: SESSION_ID,
              run_id: "run_old",
              ordinal: 1,
              role: "user",
              content: { text: "上一问" },
              anchor: null,
              citations: null,
              origin: "user",
              created_at: null,
            },
            {
              id: "m2",
              session_id: SESSION_ID,
              run_id: "run_old",
              ordinal: 2,
              role: "assistant",
              content: { text: "上一答", validated: false, draft: true },
              anchor: null,
              citations: [],
              origin: "assistant",
              created_at: null,
            },
          ],
        },
      },
    );
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    expect(await screen.findByText("上一问")).toBeTruthy();
    expect(await screen.findByText("上一答")).toBeTruthy();
    expect(screen.getByText("未经 M13 校验")).toBeTruthy();
  });

  it("sends a question, streams SSE events, dedupes by sequence and renders evidence", async () => {
    let phase = 0;
    const routes = replaceRoute(
      baseRoutes([
        {
          method: "POST",
          path: "/api/v1/study/sessions",
          handler: () => sessionPayload({ active_run_id: null }),
        },
      ]),
      {
        method: "GET",
        path: `/api/v1/study/sessions/${SESSION_ID}/messages`,
        handler: () => {
          const items = [
            {
              id: "m1",
              session_id: SESSION_ID,
              run_id: RUN_ID,
              ordinal: 1,
              role: "user",
              content: { text: "这段话在说什么？" },
              anchor: null,
              citations: null,
              origin: "user",
              created_at: null,
            },
          ];
          if (phase >= 1) {
            items.push({
              id: "m2",
              session_id: SESSION_ID,
              run_id: RUN_ID,
              ordinal: 2,
              role: "assistant",
              content: { text: "草稿回答", validated: false, draft: true, evidence_span_ids: ["span_1"] },
              anchor: null,
              citations: [
                {
                  span_id: "span_1",
                  document_id: DOC,
                  author_key: "plato",
                  work_title: "理想国",
                  section_path: ["第一卷", "第一章"],
                  block_id: "b1",
                  start: 0,
                  end: 4,
                  exact_text: "第一段文",
                  source_role: "primary_text",
                },
              ],
              origin: "assistant",
              created_at: null,
            } as never);
          }
          return { session_id: SESSION_ID, items, total: items.length };
        },
      },
    );
    const routesWithBlock = replaceRoute(routes, {
      method: "GET",
      path: "/api/v1/blocks/b1",
      handler: makeBlock("b1", "第一段文字内容", { reading_order: 0 }),
    });
    installApiMock(routesWithBlock);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();

    const textarea = screen.getByPlaceholderText("就当前段落提问…");
    await userEvent.setup().type(textarea, "这段话在说什么？");
    await userEvent.setup().click(screen.getByRole("button", { name: "发送" }));

    await waitFor(() => expect(sources.length).toBe(1));
    const source = sources[0];
    expect(source.url).toBe(`/api/v1/study/runs/${RUN_ID}/events`);
    expect(screen.getByText("正在思考…")).toBeTruthy();

    await act(async () => {
      source.emit(envelope(0, "run.started", { status: "running" }));
      source.emit(envelope(1, "tool.started", { name: "search_exact", step: 0 }));
      source.emit(envelope(1, "tool.started", { name: "search_exact", step: 0 }));
      source.emit(envelope(2, "tool.finished", { name: "search_exact", step: 0, ok: true }));
      source.emit(envelope(3, "evidence.collected", { span_ids: ["span_1"], count: 1 }));
    });
    expect(await screen.findByText(/search_exact/)).toBeTruthy();

    phase = 1;
    await act(async () => {
      source.emit(envelope(4, "run.completed", { status: "completed", answer_status: "answered" }));
    });
    expect(await screen.findByText("草稿回答")).toBeTruthy();
    expect(screen.getByText("未经 M13 校验")).toBeTruthy();
    expect(await screen.findByText("第一段文")).toBeTruthy();
    expect(screen.queryByText("正在思考…")).toBeNull();
  });

  it("jumps back to the block when clicking an evidence card", async () => {
    const routes = replaceRoute(
      baseRoutes([
        {
          method: "POST",
          path: "/api/v1/study/sessions",
          handler: sessionPayload(),
        },
      ]),
      {
        method: "GET",
        path: `/api/v1/study/sessions/${SESSION_ID}/messages`,
        handler: {
          session_id: SESSION_ID,
          total: 2,
          items: [
            {
              id: "m1",
              session_id: SESSION_ID,
              run_id: RUN_ID,
              ordinal: 1,
              role: "user",
              content: { text: "问题" },
              anchor: null,
              citations: null,
              origin: "user",
              created_at: null,
            },
            {
              id: "m2",
              session_id: SESSION_ID,
              run_id: RUN_ID,
              ordinal: 2,
              role: "assistant",
              content: { text: "回答", validated: false, draft: true },
              anchor: null,
              citations: [
                {
                  span_id: "span_1",
                  document_id: DOC,
                  author_key: "plato",
                  work_title: "理想国",
                  section_path: ["第一卷"],
                  block_id: "b1",
                  start: 0,
                  end: 4,
                  exact_text: "第一段文",
                  source_role: "primary_text",
                },
              ],
              origin: "assistant",
              created_at: null,
            },
          ],
        },
      },
    );
    const mock = installApiMock(
      replaceRoute(routes, {
        method: "GET",
        path: "/api/v1/blocks/b1",
        handler: makeBlock("b1", "第一段文字内容", { reading_order: 0 }),
      }),
    );
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "跳回原文" }));
    await waitFor(() => expect(mock.to("GET", "/api/v1/blocks/b1")).toBeDefined());
  });

  it("settles out of thinking after cancel is confirmed by run.cancelled", async () => {
    const routes = replaceRoute(baseRoutes(), {
      method: "POST",
      path: `/api/v1/study/runs/${RUN_ID}/cancel`,
      handler: {
        id: RUN_ID,
        session_id: SESSION_ID,
        status: "running",
        request: null,
        model_name: "fake",
        prompt_version: "locate-x",
        started_at: null,
        ended_at: null,
        error_code: null,
        final_payload: null,
        events_url: `/api/v1/study/runs/${RUN_ID}/events`,
        created_at: null,
        updated_at: null,
      },
    });
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    await userEvent.setup().type(screen.getByPlaceholderText("就当前段落提问…"), "问题");
    await userEvent.setup().click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(sources.length).toBe(1));
    expect(screen.getByText("正在思考…")).toBeTruthy();
    await userEvent.setup().click(screen.getByRole("button", { name: "取消" }));
    expect(await screen.findByText("正在取消…")).toBeTruthy();
    await act(async () => {
      sources[0].emit(envelope(0, "run.started", { status: "running" }));
      sources[0].emit(envelope(1, "run.cancelled", { status: "cancelled" }));
    });
    expect(await screen.findByText("已取消。")).toBeTruthy();
    expect(screen.queryByText("正在思考…")).toBeNull();
    expect(screen.queryByText("正在取消…")).toBeNull();
  });

  it("falls back to polling when SSE errors and settles the UI", async () => {
    const routes = replaceRoute(baseRoutes(), {
      method: "GET",
      path: `/api/v1/study/runs/${RUN_ID}`,
      handler: {
        id: RUN_ID,
        session_id: SESSION_ID,
        status: "completed",
        request: null,
        model_name: "fake",
        prompt_version: "locate-x",
        started_at: null,
        ended_at: null,
        error_code: null,
        final_payload: null,
        events_url: `/api/v1/study/runs/${RUN_ID}/events`,
        created_at: null,
        updated_at: null,
      },
    });
    const mock = installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    await userEvent.setup().type(screen.getByPlaceholderText("就当前段落提问…"), "问题");
    await userEvent.setup().click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(sources.length).toBe(1));
    await act(async () => {
      sources[0].fail();
    });
    await waitFor(() => expect(mock.all("GET", `/api/v1/study/runs/${RUN_ID}`).length).toBeGreaterThan(0));
    expect(await screen.findByText("已完成。")).toBeTruthy();
    expect(screen.queryByText("正在思考…")).toBeNull();
  });
});
