import { cleanup as rtlCleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { installApiMock, type Route } from "../../test/apiMock";
import { renderWithProviders } from "../../test/render";
import { AppRoutes } from "../../App";
import { resetReaderStore } from "../reader/readerStore";
import { MemoryPanel } from "./MemoryPanel";

function makeMemory(extra: Record<string, unknown> = {}) {
  return {
    id: "mem_1",
    memory_type: "concept_card",
    status: "active",
    payload: {
      concept_name: "洞穴",
      ai_summary: "AI 摘要",
      learner_paraphrase: "我的复述",
    },
    evidence: [{ span_id: "span_1", status: "active" }],
    scope_work_id: "work1",
    scope_document_id: "doc1",
    source_note_id: null,
    source_proposal_id: "proposal_1",
    supersedes_id: null,
    superseded_by: null,
    created_at: "2026-12-19T00:00:00Z",
    updated_at: "2026-12-19T00:00:00Z",
    ...extra,
  };
}

function makeProposal(extra: Record<string, unknown> = {}) {
  return {
    id: "proposal_1",
    run_id: "run_1",
    memory_type: "open_question",
    payload: { question: "洞穴指什么？" },
    evidence: [{ span_id: "span_1", status: "active" }],
    status: "pending",
    scope_work_id: "work1",
    scope_document_id: "doc1",
    source_note_id: null,
    decided_at: null,
    created_at: "2026-12-19T00:00:00Z",
    ...extra,
  };
}

afterEach(() => {
  rtlCleanup();
  resetReaderStore();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("M15 记忆面板", () => {
  it("展示待确认提案并可批准", async () => {
    const calls: string[] = [];
    const routes: Route[] = [
      {
        method: "GET",
        path: "/api/v1/memory-proposals",
        handler: () => ({ items: [makeProposal()], total: 1 }),
      },
      {
        method: "GET",
        path: "/api/v1/memories",
        handler: () => ({ items: [], total: 0 }),
      },
      {
        method: "POST",
        path: "/api/v1/memory-proposals/proposal_1/approve",
        handler: () => {
          calls.push("approve");
          return { proposal: makeProposal({ status: "approved" }), memory: makeMemory() };
        },
      },
    ];
    installApiMock(routes);
    renderWithProviders(<MemoryPanel workId="work1" />);
    expect(await screen.findByText(/洞穴指什么/)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "批准" }));
    await waitFor(() => expect(calls).toContain("approve"));
  });

  it("编辑后批准提交编辑后的 payload", async () => {
    let sent: unknown = null;
    const routes: Route[] = [
      {
        method: "GET",
        path: "/api/v1/memory-proposals",
        handler: () => ({ items: [makeProposal()], total: 1 }),
      },
      { method: "GET", path: "/api/v1/memories", handler: () => ({ items: [], total: 0 }) },
      {
        method: "POST",
        path: "/api/v1/memory-proposals/proposal_1/approve",
        handler: (call) => {
          sent = call.body;
          return { proposal: makeProposal({ status: "approved" }), memory: makeMemory() };
        },
      },
    ];
    installApiMock(routes);
    renderWithProviders(<MemoryPanel workId="work1" />);
    await screen.findByText(/洞穴指什么/);
    await userEvent.click(screen.getByRole("button", { name: "编辑后批准" }));
    const textarea = screen.getByLabelText("编辑提案 payload");
    fireEvent.change(textarea, { target: { value: '{"question":"改后的问题"}' } });
    await userEvent.click(screen.getByRole("button", { name: "提交编辑后批准" }));
    await waitFor(() =>
      expect(sent).toEqual({ edited_payload: { question: "改后的问题" } }),
    );
  });

  it("展示已确认记忆并可撤销", async () => {
    let revoked = false;
    const routes: Route[] = [
      { method: "GET", path: "/api/v1/memory-proposals", handler: () => ({ items: [], total: 0 }) },
      {
        method: "GET",
        path: "/api/v1/memories",
        handler: () => ({ items: [makeMemory()], total: 1 }),
      },
      {
        method: "POST",
        path: "/api/v1/memories/mem_1/revoke",
        handler: () => {
          revoked = true;
          return makeMemory({ status: "revoked" });
        },
      },
    ];
    installApiMock(routes);
    renderWithProviders(<MemoryPanel workId="work1" />);
    expect(await screen.findByText(/AI 摘要/)).toBeTruthy();
    expect(screen.getByText(/我的复述/)).toBeTruthy();
    await userEvent.click(screen.getAllByRole("button", { name: "撤销" })[0]);
    await waitFor(() => expect(revoked).toBe(true));
  });
});

describe("M15 记忆与概念页面", () => {
  it("/memories 页面列出记忆并支持撤销", async () => {
    let revoked = false;
    const routes: Route[] = [
      { method: "GET", path: "/api/v1/works", handler: () => ({ items: [], next_cursor: null }) },
      {
        method: "GET",
        path: "/api/v1/memories",
        handler: () => ({ items: [makeMemory()], total: 1 }),
      },
      {
        method: "POST",
        path: "/api/v1/memories/mem_1/revoke",
        handler: () => {
          revoked = true;
          return makeMemory({ status: "revoked" });
        },
      },
    ];
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, "/memories");
    expect(await screen.findByRole("heading", { name: "记忆管理" })).toBeTruthy();
    expect((await screen.findAllByText("洞穴")).length).toBeGreaterThan(0);
    await userEvent.click(screen.getAllByRole("button", { name: "撤销" })[0]);
    await waitFor(() => expect(revoked).toBe(true));
  });

  it("/concepts 页面展示概念卡、复述与未决问题", async () => {
    const routes: Route[] = [
      { method: "GET", path: "/api/v1/works", handler: () => ({ items: [], next_cursor: null }) },
      {
        method: "GET",
        path: "/api/v1/concepts",
        handler: () => ({
          items: [
            {
              id: "concept_1",
              work_id: "work1",
              canonical_name: "洞穴",
              aliases: ["cave"],
              status: "verified",
              cards: [makeMemory()],
              open_questions: ["洞穴与太阳的关系？"],
              mentions: [],
            },
          ],
          total: 1,
        }),
      },
    ];
    installApiMock(routes);
    renderWithProviders(<AppRoutes />, "/concepts");
    expect(await screen.findByRole("heading", { name: "概念" })).toBeTruthy();
    expect((await screen.findAllByText("洞穴")).length).toBeGreaterThan(0);
    expect(screen.getByText(/洞穴与太阳的关系/)).toBeTruthy();
    expect(screen.getAllByText(/AI 摘要/).length).toBeGreaterThan(0);
  });
});
