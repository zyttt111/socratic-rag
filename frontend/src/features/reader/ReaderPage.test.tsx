import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { errorResponse, installApiMock, mockPaths, notFound, type Route } from "../../test/apiMock";
import { makeBlock, makeDocument, makeNote, makeToc } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { AppRoutes } from "../../App";
import { resetReaderStore } from "./readerStore";

const B1 = "第一段文字内容";
const B2 = '第二段包含 <script>alert("x")</script> 这样的原始标记';
const B3 = "第二章的第一段";

function sectionPayload(sectionId: string, title: string, items: ReturnType<typeof makeBlock>[]) {
  return { document_id: "doc1", section_id: sectionId, section_title: title, items, next_cursor: null };
}

function readerRoutes(overrides: Route[] = []): Route[] {
  const routes: Route[] = [
    { method: "GET", path: mockPaths.document("doc1"), handler: makeDocument() },
    { method: "GET", path: mockPaths.toc("doc1"), handler: { document_id: "doc1", toc_source: "nav", nodes: makeToc() } },
    { method: "GET", path: mockPaths.position("doc1"), handler: { status: 204, body: null } },
    {
      method: "GET",
      path: mockPaths.blocks("doc1", "s1"),
      handler: sectionPayload("s1", "第一章", [
        makeBlock("b1", B1, { reading_order: 0 }),
        makeBlock("b2", B2, { reading_order: 1 }),
      ]),
    },
    {
      method: "GET",
      path: mockPaths.blocks("doc1", "s2"),
      handler: sectionPayload("s2", "第二章", [
        makeBlock("b3", B3, { section_id: "s2", section_path: ["第二编", "第二章"], reading_order: 0 }),
      ]),
    },
    { method: "GET", path: mockPaths.notes, handler: { items: [], total: 0 } },
    { method: "PUT", path: mockPaths.position("doc1"), handler: { ok: true } },
  ];
  for (const override of overrides) {
    const index = routes.findIndex(
      (route) => route.method === override.method && route.path === override.path,
    );
    if (index === -1) {
      routes.push(override);
    } else {
      routes[index] = override;
    }
  }
  return routes;
}

function renderReader(route = "/read/doc1") {
  return renderWithProviders(<AppRoutes />, route);
}

function block(id: string): HTMLElement {
  const element = document.querySelector<HTMLElement>(`[data-block-id="${id}"]`);
  if (!element) {
    throw new Error(`block ${id} not rendered`);
  }
  return element;
}

function content(): HTMLElement {
  return screen.getByTestId("reader-content");
}

function selectWithin(element: HTMLElement, start: number, end: number): void {
  const text = element.firstChild;
  if (!text) {
    throw new Error("block has no text node");
  }
  const range = document.createRange();
  range.setStart(text, start);
  range.setEnd(text, end);
  const selection = window.getSelection();
  selection?.removeAllRanges();
  selection?.addRange(range);
}

function selectAcross(first: HTMLElement, last: HTMLElement): void {
  const range = document.createRange();
  range.setStart(first.firstChild as Node, 0);
  range.setEnd(last.firstChild as Node, 3);
  const selection = window.getSelection();
  selection?.removeAllRanges();
  selection?.addRange(range);
}

function makeVisible(element: HTMLElement): void {
  element.getBoundingClientRect = () =>
    ({ top: 0, bottom: 120, left: 0, right: 300, width: 300, height: 120 }) as DOMRect;
}

afterEach(() => {
  resetReaderStore();
  vi.restoreAllMocks();
});

describe("ReaderPage 渲染与安全", () => {
  it("renders database text with stable block ids and never injects raw HTML", async () => {
    installApiMock(readerRoutes());
    const { container } = renderReader();
    await waitFor(() => expect(block("b2")).toBeTruthy());
    expect(block("b1").textContent).toBe(B1);
    expect(block("b2").textContent).toBe(B2);
    expect(container.querySelector("script")).toBeNull();
    expect(screen.getByRole("heading", { name: "第一章" })).toBeTruthy();
  });

  it("explains why a book cannot be opened", async () => {
    installApiMock([
      { method: "GET", path: mockPaths.document("doc1"), handler: notFound() },
    ]);
    renderReader();
    expect(await screen.findByText("找不到这本书")).toBeTruthy();
  });
});

describe("ReaderPage 位置恢复与保存", () => {
  it("falls back to the first chapter when no position was saved and saves after scrolling stops", async () => {
    const mock = installApiMock(readerRoutes());
    renderReader();
    await screen.findByText(B1);
    makeVisible(block("b1"));

    fireEvent.scroll(content());
    fireEvent.scroll(content());
    fireEvent.scroll(content());
    await waitFor(() => expect(mock.all("PUT", mockPaths.position("doc1"))).toHaveLength(1));
    expect(mock.to("PUT", mockPaths.position("doc1"))?.body).toEqual({
      section_id: "s1",
      block_id: "b1",
    });
    await new Promise((resolve) => setTimeout(resolve, 120));
    expect(mock.all("PUT", mockPaths.position("doc1"))).toHaveLength(1);
  });

  it("restores the saved position instead of the first chapter", async () => {
    const scrollIntoView = vi.spyOn(HTMLElement.prototype, "scrollIntoView").mockImplementation(() => {});
    installApiMock(
      readerRoutes([
        {
          method: "GET",
          path: mockPaths.position("doc1"),
          handler: {
            document_id: "doc1",
            section_id: "s2",
            block_id: "b3",
            selection_start: null,
            selection_end: null,
            pinned: false,
            updated_at: null,
            block_text: B3,
          },
        },
      ]),
    );
    renderReader();
    await screen.findByText(B3);
    expect(scrollIntoView).toHaveBeenCalled();
    expect(block("b3").classList.contains("is-highlighted")).toBe(true);
    expect(document.querySelector('[data-block-id="b1"]')).toBeNull();
  });

  it("does not let the reader's own ?section= URL override the saved position on refresh", async () => {
    // 阅读器把当前章节写进 URL；刷新时 URL 里只有 section，没有 block，
    // 必须仍旧回到保存的段落（spec 7.8 恢复顺序）。
    const scrollIntoView = vi.spyOn(HTMLElement.prototype, "scrollIntoView").mockImplementation(() => {});
    installApiMock(
      readerRoutes([
        {
          method: "GET",
          path: mockPaths.position("doc1"),
          handler: {
            document_id: "doc1",
            section_id: "s2",
            block_id: "b3",
            selection_start: null,
            selection_end: null,
            pinned: false,
            updated_at: null,
            block_text: B3,
          },
        },
      ]),
    );
    renderReader("/read/doc1?section=s2");
    await screen.findByText(B3);
    expect(scrollIntoView).toHaveBeenCalled();
    expect(block("b3").classList.contains("is-highlighted")).toBe(true);
  });

  it("reports a stale position and waits for the reader to relocate", async () => {
    const mock = installApiMock(
      readerRoutes([
        {
          method: "GET",
          path: mockPaths.position("doc1"),
          handler: errorResponse(409, "POSITION_STALE", "上次阅读位置已失效，请重新定位。"),
        },
      ]),
    );
    renderReader();
    expect(await screen.findByText(/上次保存的阅读位置已经失效/)).toBeTruthy();
    expect(mock.all("GET", mockPaths.blocks("doc1", "s1"))).toHaveLength(0);
    expect(mock.all("GET", mockPaths.blocks("doc1", "s2"))).toHaveLength(0);

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "从第一章开始" }));
    await screen.findByText(B1);
  });

  it("honours an explicit target in the URL", async () => {
    installApiMock(readerRoutes());
    renderReader("/read/doc1?section=s2&block=b3");
    await screen.findByText(B3);
    expect(document.querySelector('[data-block-id="b1"]')).toBeNull();
  });

  it("skips a chapter without text when falling back to the first readable one", async () => {
    installApiMock(
      readerRoutes([
        {
          method: "GET",
          path: mockPaths.blocks("doc1", "s1"),
          handler: sectionPayload("s1", "空的章节", []),
        },
      ]),
    );
    renderReader();
    await screen.findByText(B3);
  });
});

describe("ReaderPage 目录与跳转", () => {
  it("opens a chapter from the table of contents", async () => {
    const mock = installApiMock(readerRoutes());
    renderReader();
    await screen.findByText(B1);
    expect(mock.all("GET", mockPaths.blocks("doc1", "s2"))).toHaveLength(0);

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "第二章" }));
    await screen.findByText(B3);
  });

  it("jumps back to a note through the block API", async () => {
    const scrollIntoView = vi.spyOn(HTMLElement.prototype, "scrollIntoView").mockImplementation(() => {});
    const mock = installApiMock(
      readerRoutes([
        { method: "GET", path: mockPaths.notes, handler: { items: [makeNote()], total: 1 } },
        { method: "GET", path: mockPaths.block("b1"), handler: makeBlock("b1", B1) },
      ]),
    );
    renderReader();
    await screen.findByText("第一段文字");
    await userEvent.setup().click(screen.getByText("第一段文字"));
    expect(mock.to("GET", mockPaths.block("b1"))).toBeDefined();
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalled());
    expect(block("b1").classList.contains("is-highlighted")).toBe(true);
  });
});

describe("ReaderPage 选区", () => {
  it("explains that a selection across blocks is not supported", async () => {
    installApiMock(readerRoutes());
    renderReader();
    await screen.findByText(B1);
    selectAcross(block("b1"), block("b2"));
    fireEvent.mouseUp(content());
    expect(await screen.findByText(/只能在单个段落内选择文字/)).toBeTruthy();
    expect(screen.queryByRole("toolbar")).toBeNull();
  });

  it("offers excerpt, note and ask actions for a single-block selection", async () => {
    installApiMock(readerRoutes());
    renderReader();
    await screen.findByText(B1);
    selectWithin(block("b1"), 0, 4);
    fireEvent.mouseUp(content());
    expect(await screen.findByRole("toolbar", { name: "选中文字的操作" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "摘录" })).toBeTruthy();
    const ask = screen.getByRole("button", { name: "提问" }) as HTMLButtonElement;
    expect(ask.disabled).toBe(false);
  });
});

describe("笔记（EX2）", () => {
  function excerptNote() {
    return makeNote({ note_type: "excerpt", body_md: "> 第一段文字" });
  }

  it("creates an excerpt with the selection offsets", async () => {
    let stored: unknown[] = [];
    const mock = installApiMock(
      readerRoutes([
        {
          method: "POST",
          path: mockPaths.notes,
          handler: (call) => {
            stored = [...stored, call.body];
            return makeNote({
              note_type: "excerpt",
              body_md: (call.body as { body_md: string }).body_md,
            });
          },
        },
        {
          method: "GET",
          path: mockPaths.notes,
          handler: () => ({ items: stored.length > 0 ? [excerptNote()] : [], total: stored.length }),
        },
      ]),
    );
    renderReader();
    await screen.findByText(B1);

    selectWithin(block("b1"), 0, 4);
    fireEvent.mouseUp(content());
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "摘录" }));

    await waitFor(() => expect(mock.all("POST", mockPaths.notes)).toHaveLength(1));
    expect(mock.to("POST", mockPaths.notes)?.body).toEqual({
      document_id: "doc1",
      block_id: "b1",
      note_type: "excerpt",
      origin: "user",
      body_md: "> 第一段文",
      selection_start: 0,
      selection_end: 4,
    });
    expect(await screen.findByText("我写的")).toBeTruthy();
    expect(screen.getByText("摘录")).toBeTruthy();
    expect(screen.queryByRole("toolbar")).toBeNull();
  });

  it("writes a note only when the editor is saved", async () => {
    const mock = installApiMock(readerRoutes());
    renderReader();
    await screen.findByText(B1);

    selectWithin(block("b1"), 0, 4);
    fireEvent.mouseUp(content());
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "记笔记" }));
    expect(await screen.findByText("第一段文")).toBeTruthy();
    expect(mock.all("POST", mockPaths.notes)).toHaveLength(0);

    await user.type(screen.getByPlaceholderText("写下你对这段文字的理解…"), "这是我的理解");
    await user.click(screen.getByRole("button", { name: "保存笔记" }));
    await waitFor(() => expect(mock.all("POST", mockPaths.notes)).toHaveLength(1));
    expect(mock.to("POST", mockPaths.notes)?.body).toMatchObject({
      block_id: "b1",
      note_type: "annotation",
      origin: "user",
      body_md: "这是我的理解",
      selection_start: 0,
      selection_end: 4,
    });
  });

  it("creates a whole-paragraph note without selection offsets", async () => {
    const mock = installApiMock(readerRoutes());
    renderReader();
    await screen.findByText(B1);
    const user = userEvent.setup();
    await user.click(block("b1"));
    await user.click(screen.getByRole("button", { name: "为当前段落记笔记" }));
    await user.type(screen.getByPlaceholderText("写下笔记…"), "整段批注");
    await user.click(screen.getByRole("button", { name: "保存笔记" }));
    await waitFor(() => expect(mock.all("POST", mockPaths.notes)).toHaveLength(1));
    const body = mock.to("POST", mockPaths.notes)?.body as Record<string, unknown>;
    expect(body).toMatchObject({ block_id: "b1", body_md: "整段批注" });
    expect(body).not.toHaveProperty("selection_start");
    expect(body).not.toHaveProperty("selection_end");
  });

  it("archives on delete and only purges after an explicit confirmation", async () => {
    const note = makeNote({ note_type: "annotation", body_md: "一条批注" });
    const mock = installApiMock(
      readerRoutes([
        { method: "GET", path: mockPaths.notes, handler: { items: [note], total: 1 } },
        { method: "DELETE", path: `${mockPaths.notes}/n1`, handler: { note_id: "n1", purged: false, status: "archived" } },
      ]),
    );
    renderReader();
    await screen.findByText("一条批注");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "归档" }));
    await waitFor(() => expect(mock.all("DELETE", `${mockPaths.notes}/n1`)).toHaveLength(1));
    expect(mock.to("DELETE", `${mockPaths.notes}/n1`)?.query.get("purge")).toBeNull();
  });

  it("edits an existing note through PATCH", async () => {
    const note = makeNote({ note_type: "annotation", body_md: "旧内容" });
    const mock = installApiMock(
      readerRoutes([
        { method: "GET", path: mockPaths.notes, handler: { items: [note], total: 1 } },
        { method: "PATCH", path: `${mockPaths.notes}/n1`, handler: (call) => ({ ...note, ...(call.body as object) }) },
      ]),
    );
    renderReader();
    await screen.findByText("旧内容");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "编辑" }));
    const textarea = screen.getByDisplayValue("旧内容");
    await user.clear(textarea);
    await user.type(textarea, "新内容");
    await user.click(screen.getByRole("button", { name: "保存笔记" }));
    await waitFor(() => expect(mock.all("PATCH", `${mockPaths.notes}/n1`)).toHaveLength(1));
    expect(mock.to("PATCH", `${mockPaths.notes}/n1`)?.body).toEqual({
      body_md: "新内容",
      note_type: "annotation",
    });
  });

  it("labels AI notes and keeps stale notes read-only", async () => {
    const notes = [
      makeNote({ id: "ai1", note_type: "ai_summary", origin: "ai", body_md: "AI 的解读", source_run_id: "run_1" }),
      makeNote({ id: "st1", status: "source_stale", body_md: "来源已删的笔记" }),
    ];
    installApiMock(readerRoutes([{ method: "GET", path: mockPaths.notes, handler: { items: notes, total: 2 } }]));
    renderReader();
    expect(await screen.findByText("AI 生成")).toBeTruthy();
    expect(screen.getByText("来源已删的笔记").closest(".note-item")?.querySelectorAll("button")).toHaveLength(0);
    expect(screen.getByText("来源已删除", { selector: ".badge-stale" })).toBeTruthy();
  });
});
