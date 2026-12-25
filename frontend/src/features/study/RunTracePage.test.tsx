import { cleanup, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AppRoutes } from "../../App";
import { installApiMock, type Route as MockRoute } from "../../test/apiMock";
import { renderWithProviders } from "../../test/render";
import { eventSummary } from "./RunTracePage";

const TRACE = {
  run_id: "run_1",
  events: [
    {
      sequence: 0,
      event_type: "run.started",
      payload: { status: "running" },
      created_at: "2026-12-24T00:00:00Z",
    },
    {
      sequence: 1,
      event_type: "model.started",
      payload: { step: 0 },
      created_at: null,
    },
    {
      sequence: 2,
      event_type: "model.completed",
      payload: { step: 0, finish_reason: "tool_calls", usage: {} },
      created_at: null,
    },
    {
      sequence: 3,
      event_type: "tool.started",
      payload: { name: "search_exact", step: 0 },
      created_at: null,
    },
    {
      sequence: 4,
      event_type: "tool.finished",
      payload: { name: "search_exact", ok: true, elapsed_ms: 12, step: 0 },
      created_at: null,
    },
    {
      sequence: 5,
      event_type: "tool.finished",
      payload: { name: "read_span", ok: false, code: "SPAN_NOT_FOUND", elapsed_ms: 3 },
      created_at: null,
    },
    {
      sequence: 6,
      event_type: "evidence.collected",
      payload: { span_ids: ["s1", "s2"] },
      created_at: null,
    },
    {
      sequence: 7,
      event_type: "run.failed",
      payload: { status: "failed", error_code: "TIMEOUT" },
      created_at: null,
    },
  ],
  graph_events: [
    {
      run_id: "run_1",
      session_id: "session_1",
      node: "draft",
      event: "graph.node.end",
      attempt: 1,
      status: "ok",
      elapsed_ms: 42,
      error_code: null,
    },
  ],
};

function routes(extra: MockRoute[] = []): MockRoute[] {
  // 额外路由放在前面：installApiMock 取第一条匹配，便于测试覆盖默认 trace。
  return [
    ...extra,
    { method: "GET", path: "/api/v1/study/runs/run_1/trace", handler: TRACE },
  ];
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("M21 简化 Trace 页", () => {
  it("展示模型、工具成功/失败、证据与运行失败事件", async () => {
    installApiMock(routes());
    renderWithProviders(<AppRoutes />, "/runs/run_1");
    expect(await screen.findByText("工具完成：search_exact 成功 · 12 ms · 第 0 步")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "运行轨迹" })).toBeTruthy();
    expect(
      screen.getByText("工具完成：read_span 失败（SPAN_NOT_FOUND） · 3 ms"),
    ).toBeTruthy();
    expect(screen.getByText("收集证据：2 条")).toBeTruthy();
    expect(screen.getByText("执行失败：TIMEOUT")).toBeTruthy();
    expect(screen.getByText("模型请求完成：第 0 步 · tool_calls")).toBeTruthy();
  });

  it("有图节点事件时单独展示", async () => {
    installApiMock(routes());
    renderWithProviders(<AppRoutes />, "/runs/run_1");
    const graph = await screen.findByRole("region", { name: "图节点事件" });
    expect(graph.textContent).toContain("draft");
    expect(graph.textContent).toContain("graph.node.end");
    expect(graph.textContent).toContain("42 ms");
  });

  it("无图节点事件时不渲染该区块", async () => {
    installApiMock(routes([
      {
        method: "GET",
        path: "/api/v1/study/runs/run_1/trace",
        handler: { ...TRACE, graph_events: [] },
      },
    ]));
    renderWithProviders(<AppRoutes />, "/runs/run_1");
    expect(await screen.findByText("收集证据：2 条")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "图节点事件" })).toBeNull();
  });

  it("没有事件时显示空状态", async () => {
    installApiMock([
      {
        method: "GET",
        path: "/api/v1/study/runs/run_1/trace",
        handler: { run_id: "run_1", events: [], graph_events: [] },
      },
    ]);
    renderWithProviders(<AppRoutes />, "/runs/run_1");
    expect(await screen.findByText("没有事件记录。")).toBeTruthy();
  });

  it("读取失败显示错误", async () => {
    installApiMock([
      {
        method: "GET",
        path: "/api/v1/study/runs/run_1/trace",
        handler: { status: 404, body: { error: { code: "RUN_NOT_FOUND", message: "Run 不存在", request_id: "r" } } },
      },
    ]);
    renderWithProviders(<AppRoutes />, "/runs/run_1");
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toContain("Run 不存在");
  });

});

describe("eventSummary", () => {
  it("汇总工具与模型事件", () => {
    expect(
      eventSummary({
        event_type: "tool.started",
        payload: { name: "read_neighbors", step: 2 },
      }),
    ).toBe("工具开始：read_neighbors · 第 2 步");
    expect(
      eventSummary({
        event_type: "answer.validation_failed",
        payload: { errors: ["unknown_span", "socratic_leak"] },
      }),
    ).toBe("回答校验失败：unknown_span、socratic_leak");
  });
});
