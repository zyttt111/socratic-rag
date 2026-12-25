import { act, screen, waitFor, within } from "@testing-library/react";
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
          handler: sessionPayload({ message_count: 3, active_run_id: null }),
        },
      ]),
      {
        method: "GET",
        path: `/api/v1/study/sessions/${SESSION_ID}/messages`,
        handler: {
          session_id: SESSION_ID,
          total: 3,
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
            {
              id: "m3",
              session_id: SESSION_ID,
              run_id: "run_old",
              ordinal: 3,
              role: "assistant",
              content: {
                text: "已校验回答",
                validated: true,
                draft: false,
                answer_status: "answered",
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
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    expect(await screen.findByText("上一问")).toBeTruthy();
    expect(await screen.findByText("上一答")).toBeTruthy();
    expect(screen.getByText("未经 M13 校验")).toBeTruthy();
    expect(await screen.findByText("已校验回答")).toBeTruthy();
    expect(screen.getByText("已校验")).toBeTruthy();
    expect(screen.getByText("AI 回答")).toBeTruthy();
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

describe("StudyPanel M21 重连、失败重试与轨迹入口", () => {
  function runPayload(status: string, extra: Record<string, unknown> = {}) {
    return {
      id: RUN_ID,
      session_id: SESSION_ID,
      status,
      request: {
        query: "这段话在说什么？",
        mode: "locate",
        anchor: {
          work_id: "work1",
          edition_id: "ed1",
          document_id: DOC,
          section_id: "s1",
          block_id: "b1",
        },
        scope: { document_ids: [DOC], work_ids: [], author_keys: [], section_id: null, source_roles: ["primary_text"] },
        client_context: {},
      },
      model_name: "fake",
      prompt_version: "locate-x",
      started_at: null,
      ended_at: null,
      error_code: null,
      final_payload: null,
      interrupt: null,
      events_url: `/api/v1/study/runs/${RUN_ID}/events`,
      created_at: null,
      updated_at: null,
      ...extra,
    };
  }

  it("SSE 断开且仍在运行时显示轮询提示并可重新连接", async () => {
    const routes = replaceRoute(baseRoutes(), {
      method: "GET",
      path: `/api/v1/study/runs/${RUN_ID}`,
      handler: runPayload("running"),
    });
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    const user = userEvent.setup();
    await user.type(screen.getByPlaceholderText("就当前段落提问…"), "问题");
    await user.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(sources.length).toBe(1));

    await act(async () => {
      sources[0].emit(envelope(0, "run.started", { status: "running" }));
      sources[0].fail();
    });
    expect(await screen.findByText("实时连接中断，正在轮询状态…")).toBeTruthy();
    expect(screen.getByText("正在思考…")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "重新连接" }));
    await waitFor(() => expect(sources.length).toBe(2));
    expect(screen.queryByText("实时连接中断，正在轮询状态…")).toBeNull();
  });

  it("failed 终态显示错误码并提供重试，按原 request 新建 Run", async () => {
    const routes = replaceRoute(baseRoutes(), {
      method: "GET",
      path: `/api/v1/study/runs/${RUN_ID}`,
      handler: runPayload("failed", { error_code: "TIMEOUT" }),
    });
    const mock = installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    const user = userEvent.setup();
    await user.type(screen.getByPlaceholderText("就当前段落提问…"), "问题");
    await user.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(sources.length).toBe(1));

    await act(async () => {
      sources[0].emit(envelope(0, "run.started", { status: "running" }));
      sources[0].emit(envelope(1, "run.failed", { status: "failed", error_code: "TIMEOUT" }));
    });
    expect(await screen.findByText("失败：TIMEOUT")).toBeTruthy();
    const retry = await screen.findByRole("button", { name: "重试" });
    await waitFor(() => expect((retry as HTMLButtonElement).disabled).toBe(false));
    expect(screen.getByRole("link", { name: "查看轨迹" }).getAttribute("href")).toBe(`/runs/${RUN_ID}`);

    await user.click(retry);
    await waitFor(() => expect(mock.all("POST", "/api/v1/study/runs").length).toBe(2));
    expect(mock.all("POST", "/api/v1/study/runs")[1].body).toMatchObject({
      session_id: SESSION_ID,
      query: "这段话在说什么？",
      mode: "locate",
    });
  });
});

describe("StudyPanel M12 中断卡", () => {
  function runPayload(status: string, extra: Record<string, unknown> = {}) {
    return {
      id: RUN_ID,
      session_id: SESSION_ID,
      status,
      request: null,
      model_name: "fake",
      prompt_version: "locate-x",
      started_at: null,
      ended_at: null,
      error_code: null,
      final_payload: null,
      interrupt: null,
      events_url: `/api/v1/study/runs/${RUN_ID}/events`,
      created_at: null,
      updated_at: null,
      ...extra,
    };
  }

  function routesWithInterrupt(interrupt: Record<string, unknown>, resumeHandler: Route["handler"]) {
    let routes = baseRoutes();
    routes = replaceRoute(routes, {
      method: "POST",
      path: "/api/v1/study/sessions",
      handler: sessionPayload({ active_run_id: RUN_ID }),
    });
    routes = replaceRoute(routes, {
      method: "GET",
      path: `/api/v1/study/runs/${RUN_ID}`,
      handler: runPayload("awaiting_confirmation", { interrupt }),
    });
    routes = replaceRoute(routes, {
      method: "POST",
      path: `/api/v1/study/runs/${RUN_ID}/resume`,
      handler: resumeHandler,
    });
    return routes;
  }

  it("renders ask_user clarification card and submits select resume", async () => {
    const interrupt = {
      kind: "ask_user",
      proposal_id: null,
      candidates: [
        {
          work_id: "work_1",
          work_title: "理想国",
          document_id: DOC,
          section_id: "s1",
          block_id: "b1",
          section_path: ["第七卷"],
        },
      ],
      missing: ["section_id"],
      prompt: "请选择要使用的阅读位置。",
    };
    const routes = routesWithInterrupt(interrupt, () => runPayload("running"));
    const mock = installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();

    expect(await screen.findByRole("region", { name: "澄清卡" })).toBeTruthy();
    const card = screen.getByRole("region", { name: "澄清卡" });
    expect(within(card).getByText(/理想国/)).toBeTruthy();
    await userEvent.setup().click(within(card).getByRole("button", { name: /理想国/ }));
    await waitFor(() => expect(mock.to("POST", `/api/v1/study/runs/${RUN_ID}/resume`)).toBeDefined());
    expect(mock.to("POST", `/api/v1/study/runs/${RUN_ID}/resume`)?.body).toEqual({
      decision: "select",
      selected_choice: "b1",
    });
  });

  it("renders await_confirmation card and submits approve, edit_approve and reject", async () => {
    const interrupt = {
      kind: "await_confirmation",
      proposal_id: "proposal_run_test_1",
      candidates: [],
      missing: [],
      prompt: "请确认是否保存该记忆提案。",
    };
    const routes = routesWithInterrupt(interrupt, () =>
      runPayload("awaiting_confirmation", { interrupt }),
    );
    const mock = installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();

    expect(await screen.findByRole("region", { name: "确认卡" })).toBeTruthy();
    expect(screen.getByText(/proposal_run_test_1/)).toBeTruthy();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "批准" }));
    await waitFor(() => expect(mock.to("POST", `/api/v1/study/runs/${RUN_ID}/resume`)).toBeDefined());
    expect(mock.to("POST", `/api/v1/study/runs/${RUN_ID}/resume`)?.body).toEqual({
      decision: "approve",
      proposal_id: "proposal_run_test_1",
    });

    await user.click(screen.getByRole("button", { name: "编辑后批准" }));
    await waitFor(() =>
      expect(mock.all("POST", `/api/v1/study/runs/${RUN_ID}/resume`).length).toBe(2),
    );
    expect(mock.all("POST", `/api/v1/study/runs/${RUN_ID}/resume`)[1].body).toEqual({
      decision: "edit_approve",
      proposal_id: "proposal_run_test_1",
      edited_payload: null,
    });

    await user.click(screen.getByRole("button", { name: "拒绝" }));
    await waitFor(() =>
      expect(mock.all("POST", `/api/v1/study/runs/${RUN_ID}/resume`).length).toBe(3),
    );
    expect(mock.all("POST", `/api/v1/study/runs/${RUN_ID}/resume`)[2].body).toEqual({
      decision: "reject",
      proposal_id: "proposal_run_test_1",
    });
  });

  it("keeps the card and shows error when resume returns 422", async () => {
    const interrupt = {
      kind: "ask_user",
      proposal_id: null,
      candidates: [
        { document_id: DOC, section_id: "s1", block_id: "b1", work_title: "理想国", section_path: [] },
      ],
      missing: [],
      prompt: "请选择要使用的阅读位置。",
    };
    const routes = routesWithInterrupt(interrupt, {
      status: 422,
      body: {
        error: {
          code: "INVALID_ARGUMENTS",
          message: "selected_choice 不在候选列表中。",
          request_id: "req_test",
          details: { reason: "invalid_decision" },
        },
      },
    });
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    expect(await screen.findByRole("region", { name: "澄清卡" })).toBeTruthy();
    const card = screen.getByRole("region", { name: "澄清卡" });
    await userEvent.setup().click(within(card).getByRole("button", { name: /理想国/ }));
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByRole("region", { name: "澄清卡" })).toBeTruthy();
  });
});

describe("StudyPanel M13b 支持度、拒答卡与一般性讨论", () => {
  function validatedMessage(blocks: unknown[], citations: unknown[] = []) {
    return {
      id: "m_valid",
      session_id: SESSION_ID,
      run_id: "run_old",
      ordinal: 2,
      role: "assistant",
      content: {
        text: "已校验回答",
        validated: true,
        draft: false,
        answer_status: "answered",
        answer_blocks: blocks,
        discussion_mode: false,
        disclaimer: null,
      },
      anchor: null,
      citations,
      origin: "assistant",
      created_at: null,
    };
  }

  function refusalRun() {
    return {
      id: RUN_ID,
      session_id: SESSION_ID,
      status: "completed",
      request: null,
      model_name: "fake",
      prompt_version: "locate-x",
      started_at: null,
      ended_at: null,
      error_code: null,
      final_payload: {
        run_id: RUN_ID,
        status: "insufficient_evidence",
        answer_blocks: [],
        evidence_groups: [],
        citations: [],
        teaching: null,
        discussion_mode: false,
        missing_authors: [],
        memory_proposals: [],
        warnings: ["NO_EVIDENCE"],
      },
      interrupt: null,
      events_url: `/api/v1/study/runs/${RUN_ID}/events`,
      created_at: null,
      updated_at: null,
    };
  }

  function refusalHistory() {
    return {
      session_id: SESSION_ID,
      total: 2,
      items: [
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
        {
          id: "m2",
          session_id: SESSION_ID,
          run_id: RUN_ID,
          ordinal: 2,
          role: "assistant",
          content: { text: "未在当前书库中找到足够依据。", validated: true, draft: false, answer_status: "insufficient_evidence" },
          anchor: null,
          citations: [],
          origin: "assistant",
          created_at: null,
        },
      ],
    };
  }

  it("renders claim blocks with support badges and links only claim evidence", async () => {
    const spanText = {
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
    };
    const spanNote = {
      ...spanText,
      span_id: "span_2",
      exact_text: "注释原文",
      source_role: "translator_note",
    };
    const routes = replaceRoute(
      baseRoutes(),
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
              content: { text: "问题" },
              anchor: null,
              citations: null,
              origin: "user",
              created_at: null,
            },
            validatedMessage(
              [
                {
                  claim_id: "claim_1",
                  text: "原文事实",
                  claim_type: "textual_fact",
                  frame: "per_author",
                  author_key: "plato",
                  evidence_span_ids: ["span_1"],
                  citation_ids: ["cit_1"],
                  support: "direct_text",
                },
                {
                  claim_id: "claim_2",
                  text: "AI 解释",
                  claim_type: "ai_interpretation",
                  frame: "per_author",
                  author_key: "plato",
                  evidence_span_ids: ["span_2"],
                  citation_ids: ["cit_2"],
                  support: "commentary",
                },
              ],
              [spanText, spanNote],
            ),
          ],
        },
      },
    );
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    expect(await screen.findByText("原文事实")).toBeTruthy();
    expect(screen.getByText("原文直证")).toBeTruthy();
    expect(screen.getByText("注释依据")).toBeTruthy();
    const claims = screen.getAllByRole("listitem").filter((el) => el.className === "claim-block");
    expect(claims).toHaveLength(2);
    expect(within(claims[0]).getByText("洞穴原文")).toBeTruthy();
    expect(within(claims[0]).queryByText("注释原文")).toBeNull();
    expect(within(claims[1]).getByText("注释原文")).toBeTruthy();
    expect(within(claims[1]).queryByText("洞穴原文")).toBeNull();
  });

  function refusalRoutes(overrides: Route[] = []) {
    let routes = baseRoutes();
    routes = replaceRoute(routes, {
      method: "POST",
      path: "/api/v1/study/sessions",
      handler: sessionPayload({ active_run_id: RUN_ID }),
    });
    routes = replaceRoute(routes, {
      method: "GET",
      path: `/api/v1/study/runs/${RUN_ID}`,
      handler: refusalRun(),
    });
    routes = replaceRoute(routes, {
      method: "GET",
      path: `/api/v1/study/sessions/${SESSION_ID}/messages`,
      handler: refusalHistory(),
    });
    for (const route of overrides) {
      routes = replaceRoute(routes, route);
    }
    return routes;
  }

  async function mountRefusalCard(overrides: Route[] = []) {
    const routes = refusalRoutes(overrides);
    const mock = installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    await waitFor(() => expect(sources.length).toBe(1));
    await act(async () => {
      sources[0].emit(envelope(0, "run.started", { status: "running" }));
      sources[0].emit(
        envelope(1, "run.completed", {
          status: "completed",
          answer_status: "insufficient_evidence",
          validated: true,
        }),
      );
    });
    const card = await screen.findByRole("region", { name: "拒答卡" });
    return { card, mock };
  }

  it("refusal card expand retrieval creates a new run with expand_retrieval flag", async () => {
    const { card, mock } = await mountRefusalCard([
      {
        method: "POST",
        path: "/api/v1/study/runs",
        handler: {
          run_id: "run_expand",
          session_id: SESSION_ID,
          status: "pending",
          events_url: "/api/v1/study/runs/run_expand/events",
        },
      },
    ]);
    expect(within(card).getByText("未在当前书库中找到足够依据。")).toBeTruthy();
    await userEvent.setup().click(within(card).getByRole("button", { name: "扩大检索" }));
    await waitFor(() => expect(mock.all("POST", "/api/v1/study/runs").length).toBe(1));
    expect(mock.all("POST", "/api/v1/study/runs")[0].body).toMatchObject({
      session_id: SESSION_ID,
      query: "这段话在说什么？",
      mode: "locate",
      client_context: { expand_retrieval: true },
    });
  });

  it("refusal card general discussion calls endpoint", async () => {
    const overrides: Route[] = [
      {
        method: "POST",
        path: `/api/v1/study/runs/${RUN_ID}/general-discussion`,
        handler: {
          run_id: "run_discussion",
          session_id: SESSION_ID,
          status: "pending",
          events_url: "/api/v1/study/runs/run_discussion/events",
        },
      },
    ];
    const routes = refusalRoutes(overrides);
    const mock = installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    await waitFor(() => expect(sources.length).toBe(1));
    await act(async () => {
      sources[0].emit(envelope(0, "run.started", { status: "running" }));
      sources[0].emit(
        envelope(1, "run.completed", {
          status: "completed",
          answer_status: "insufficient_evidence",
          validated: true,
        }),
      );
    });
    const card = await screen.findByRole("region", { name: "拒答卡" });
    await userEvent.setup().click(within(card).getByRole("button", { name: "转为一般性讨论" }));
    await waitFor(() =>
      expect(mock.to("POST", `/api/v1/study/runs/${RUN_ID}/general-discussion`)).toBeDefined(),
    );
  });

  it("refusal card change book navigates to library", async () => {
    const routes = refusalRoutes([
      { method: "GET", path: "/api/v1/works", handler: { items: [], total: 0 } },
      { method: "GET", path: "/api/v1/authors", handler: { items: [], total: 0 } },
      { method: "GET", path: "/api/v1/documents", handler: { items: [], total: 0 } },
      { method: "GET", path: "/api/v1/imports", handler: { items: [], total: 0 } },
    ]);
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    await waitFor(() => expect(sources.length).toBe(1));
    await act(async () => {
      sources[0].emit(envelope(0, "run.started", { status: "running" }));
      sources[0].emit(
        envelope(1, "run.completed", {
          status: "completed",
          answer_status: "insufficient_evidence",
          validated: true,
        }),
      );
    });
    const card = await screen.findByRole("region", { name: "拒答卡" });
    await userEvent.setup().click(within(card).getByRole("button", { name: "更换书籍" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "拒答卡" })).toBeNull());
  });

  it("renders general discussion message with disclaimer and distinct style", async () => {
    const routes = replaceRoute(baseRoutes(), {
      method: "GET",
      path: `/api/v1/study/sessions/${SESSION_ID}/messages`,
      handler: {
        session_id: SESSION_ID,
        total: 2,
        items: [
          {
            id: "m1",
            session_id: SESSION_ID,
            run_id: "run_disc",
            ordinal: 1,
            role: "user",
            content: { text: "转为一般性讨论", discussion_mode: true },
            anchor: null,
            citations: null,
            origin: "user",
            created_at: null,
          },
          {
            id: "m2",
            session_id: SESSION_ID,
            run_id: "run_disc",
            ordinal: 2,
            role: "assistant",
            content: {
              text: "这是一般性讨论正文",
              validated: true,
              draft: false,
              answer_status: "insufficient_evidence",
              answer_blocks: [],
              discussion_mode: true,
              disclaimer: "该段为一般性讨论，无当前书库原文依据。",
            },
            anchor: null,
            citations: [],
            origin: "assistant",
            created_at: null,
          },
        ],
      },
    });
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, `/read/${DOC}`);
    await openStudyTabAndClickBlock();
    expect(await screen.findByText("这是一般性讨论正文")).toBeTruthy();
    expect(screen.getByText("AI 一般性讨论")).toBeTruthy();
    expect(screen.getByText("无原文依据")).toBeTruthy();
    expect(screen.getByText("该段为一般性讨论，无当前书库原文依据。")).toBeTruthy();
  });
});
