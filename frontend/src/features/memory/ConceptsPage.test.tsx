import { cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { installApiMock, type Route } from "../../test/apiMock";
import { renderWithProviders } from "../../test/render";
import { AppRoutes } from "../../App";
import ConceptsPage from "./ConceptsPage";

function makeConcept(extra: Record<string, unknown> = {}) {
  return {
    id: "concept_1",
    work_id: "work1",
    canonical_name: "洞穴",
    aliases: ["cave"],
    status: "verified",
    cards: [],
    open_questions: ["洞穴与太阳的关系？"],
    mentions: [],
    ...extra,
  };
}

function makeMention(extra: Record<string, unknown> = {}) {
  return {
    id: "mention_1",
    span_id: null,
    block_id: "b1",
    document_id: "doc1",
    section_id: "s1",
    section_path: ["第一卷", "第一章"],
    match_start: 3,
    match_end: 5,
    exact_text: "洞穴",
    matched_term: "洞穴",
    mention_kind: "occurrence",
    verification_status: "candidate",
    ...extra,
  };
}

const WORKS = [
  { id: "work1", title: "理想国" },
  { id: "work2", title: "庄子" },
];

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("M20 概念页出现位置", () => {
  it("展开出现位置时读取详情并给出阅读器跳转链接", async () => {
    const routes: Route[] = [
      { method: "GET", path: "/api/v1/works", handler: () => ({ items: WORKS, next_cursor: null }) },
      {
        method: "GET",
        path: "/api/v1/concepts",
        handler: () => ({ items: [makeConcept()], total: 1 }),
      },
      {
        method: "GET",
        path: "/api/v1/concepts/concept_1",
        handler: () => makeConcept({ mentions: [makeMention()] }),
      },
    ];
    installApiMock(routes);
    renderWithProviders(<ConceptsPage />);
    const toggle = await screen.findByRole("button", { name: /出现位置（0 处）/ });
    await userEvent.click(toggle);
    expect(await screen.findByText("洞穴", { selector: "a" })).toBeTruthy();
    expect(screen.getByText(/第一卷 \/ 第一章/)).toBeTruthy();
    expect(screen.getByText(/第一卷 \/ 第一章 · 出现/)).toBeTruthy();
    const link = screen.getByRole("link", { name: "洞穴" });
    expect(link.getAttribute("href")).toBe(
      "/read/doc1?section=s1&block=b1&start=3&end=5",
    );
  });

  it("出现位置为空时显示提示而不报错", async () => {
    const routes: Route[] = [
      { method: "GET", path: "/api/v1/works", handler: () => ({ items: WORKS, next_cursor: null }) },
      {
        method: "GET",
        path: "/api/v1/concepts",
        handler: () => ({ items: [makeConcept()], total: 1 }),
      },
      {
        method: "GET",
        path: "/api/v1/concepts/concept_1",
        handler: () => makeConcept({ mentions: [] }),
      },
    ];
    installApiMock(routes);
    renderWithProviders(<ConceptsPage />);
    await userEvent.click(await screen.findByRole("button", { name: /出现位置（0 处）/ }));
    expect(await screen.findByText("暂无出现位置。")).toBeTruthy();
  });

  it("按作品筛选时把 work_id 传给概念列表接口", async () => {
    const mock = installApiMock([
      { method: "GET", path: "/api/v1/works", handler: () => ({ items: WORKS, next_cursor: null }) },
      {
        method: "GET",
        path: "/api/v1/concepts",
        handler: () => ({ items: [makeConcept()], total: 1 }),
      },
    ]);
    renderWithProviders(<ConceptsPage />);
    await screen.findByText("洞穴");
    await userEvent.selectOptions(screen.getByLabelText("作品"), "work2");
    await waitFor(() => {
      const calls = mock.all("GET", "/api/v1/concepts");
      expect(calls.some((call) => call.query.get("work_id") === "work2")).toBe(true);
    });
  });

  it("截断时显示提示", async () => {
    const routes: Route[] = [
      { method: "GET", path: "/api/v1/works", handler: () => ({ items: WORKS, next_cursor: null }) },
      {
        method: "GET",
        path: "/api/v1/concepts",
        handler: () => ({ items: [makeConcept()], total: 1 }),
      },
      {
        method: "GET",
        path: "/api/v1/concepts/concept_1",
        handler: () => makeConcept({ mentions: [makeMention()], mentions_truncated: true }),
      },
    ];
    installApiMock(routes);
    renderWithProviders(<ConceptsPage />);
    await userEvent.click(await screen.findByRole("button", { name: /出现位置（0 处）/ }));
    expect(await screen.findByText(/仅显示前 1 处/)).toBeTruthy();
  });

  it("/concepts 路由仍可访问", async () => {
    installApiMock([
      { method: "GET", path: "/api/v1/works", handler: () => ({ items: WORKS, next_cursor: null }) },
      {
        method: "GET",
        path: "/api/v1/concepts",
        handler: () => ({ items: [makeConcept()], total: 1 }),
      },
    ]);
    renderWithProviders(<AppRoutes />, "/concepts");
    expect(await screen.findByRole("heading", { name: "概念" })).toBeTruthy();
  });
});
