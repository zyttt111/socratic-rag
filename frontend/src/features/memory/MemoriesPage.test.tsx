import { cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { installApiMock, type Route } from "../../test/apiMock";
import { renderWithProviders } from "../../test/render";
import MemoriesPage from "./MemoriesPage";

function makeMemory(extra: Record<string, unknown> = {}) {
  return {
    id: "mem_1",
    memory_type: "concept_card",
    status: "active",
    payload: { concept_name: "洞穴", ai_summary: "AI 摘要", learner_paraphrase: "我的复述" },
    evidence: [],
    scope_work_id: "work1",
    scope_document_id: null,
    source_note_id: null,
    source_proposal_id: null,
    supersedes_id: null,
    superseded_by: null,
    created_at: "2026-12-19T00:00:00Z",
    updated_at: "2026-12-19T00:00:00Z",
    ...extra,
  };
}

const WORKS = [
  { id: "work1", title: "理想国" },
  { id: "work2", title: "庄子" },
];

function routes(extra: Route[] = []): Route[] {
  const base: Route[] = [
    { method: "GET", path: "/api/v1/works", handler: () => ({ items: WORKS, next_cursor: null }) },
    { method: "GET", path: "/api/v1/memories", handler: () => ({ items: [makeMemory()], total: 1 }) },
  ];
  return [...base, ...extra];
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("M20 记忆页筛选与导出 UI", () => {
  it("作品下拉来自 /works 并传 work_id 给记忆接口", async () => {
    const mock = installApiMock(routes());
    renderWithProviders(<MemoriesPage />);
    await screen.findByText("洞穴");
    await userEvent.selectOptions(screen.getByLabelText("作品"), "work2");
    await waitFor(() => {
      const calls = mock.all("GET", "/api/v1/memories");
      expect(calls.some((call) => call.query.get("work_id") === "work2")).toBe(true);
    });
  });

  it("concept_id 与含全局记忆开关传给记忆接口", async () => {
    const mock = installApiMock(routes());
    renderWithProviders(<MemoriesPage />);
    await screen.findByText("洞穴");
    await userEvent.type(screen.getByLabelText("概念"), "concept_1");
    await userEvent.click(screen.getByLabelText("含全局记忆"));
    await waitFor(() => {
      const calls = mock.all("GET", "/api/v1/memories");
      expect(
        calls.some(
          (call) =>
            call.query.get("concept_id") === "concept_1" &&
            call.query.get("include_global") === "true",
        ),
      ).toBe(true);
    });
  });

  it("导出 JSON / Markdown 链接带 format 参数，历史开关带 include_history", async () => {
    installApiMock(routes());
    renderWithProviders(<MemoriesPage />);
    await screen.findByText("洞穴");
    const json = screen.getByRole("link", { name: "导出 JSON" });
    const md = screen.getByRole("link", { name: "导出 Markdown" });
    expect(json.getAttribute("href")).toBe("/api/v1/export?format=json");
    expect(md.getAttribute("href")).toBe("/api/v1/export?format=markdown");

    await userEvent.click(screen.getByLabelText("导出包含历史版本与提案"));
    expect(screen.getByRole("link", { name: "导出 JSON" }).getAttribute("href")).toBe(
      "/api/v1/export?format=json&include_history=true",
    );
    expect(screen.getByRole("link", { name: "导出 Markdown" }).getAttribute("href")).toBe(
      "/api/v1/export?format=markdown&include_history=true",
    );
  });

  it("展示导出说明且不包含密钥", async () => {
    installApiMock(routes());
    renderWithProviders(<MemoriesPage />);
    await screen.findByText("洞穴");
    expect(screen.getByText(/不包含原书文件、源文件路径与密钥/)).toBeTruthy();
  });
});
