import { cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { installApiMock, type Route } from "../../test/apiMock";
import { makeDocument, makeNote, makeToc } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import App from "../../App";
import NotesPage from "./NotesPage";

function documentSummary() {
  const document = makeDocument();
  return {
    id: document.id,
    work_id: document.work_id,
    work_title: document.work_title,
    author_key: document.author_key,
    author_name: document.author_name,
    edition_id: document.edition_id,
    translator: document.translator,
    file_format: document.file_format,
    parser_version: document.parser_version,
    status: document.status,
    cover_url: document.cover_url,
    quality: document.quality,
    created_at: document.created_at,
    updated_at: document.updated_at,
  };
}

function baseRoutes(extra: Route[] = []): Route[] {
  const routes: Route[] = [
    { method: "GET", path: "/api/v1/documents", handler: () => ({ items: [documentSummary()] }) },
    { method: "GET", path: "/api/v1/documents/doc1/toc", handler: () => ({ document_id: "doc1", toc_source: "nav", nodes: makeToc() }) },
    { method: "GET", path: "/api/v1/notes", handler: () => ({ items: [makeNote()], total: 1 }) },
  ];
  for (const override of extra) {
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

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("M20 EX5 笔记管理页", () => {
  it("展示笔记列表并按来源标签分层", async () => {
    const routes = baseRoutes([
      {
        method: "GET",
        path: "/api/v1/notes",
        handler: () => ({
          items: [
            makeNote({ id: "n1", origin: "user", body_md: "我的笔记" }),
            makeNote({ id: "n2", origin: "ai", note_type: "ai_summary", body_md: "AI 笔记" }),
          ],
          total: 2,
        }),
      },
    ]);
    installApiMock(routes);
    renderWithProviders(<NotesPage />);
    expect(await screen.findByRole("heading", { name: "笔记管理" })).toBeTruthy();
    expect(await screen.findByText("我的笔记")).toBeTruthy();
    expect(screen.getByText("AI 笔记")).toBeTruthy();
    expect(screen.getAllByText("我写的").length).toBeGreaterThan(0);
    expect(screen.getAllByText("AI 生成").length).toBeGreaterThan(0);
  });

  it("筛选条件写入 URL query 并传给 GET /notes", async () => {
    const mock = installApiMock(baseRoutes());
    renderWithProviders(<NotesPage />, "/notes?document_id=doc1&section_id=s1&status=active&origin=user&note_type=annotation");
    await screen.findByText("第一段文字");
    const calls = mock.all("GET", "/api/v1/notes");
    const query = calls[0].query;
    expect(query.get("document_id")).toBe("doc1");
    expect(query.get("section_id")).toBe("s1");
    expect(query.get("status")).toBe("active");
    expect(query.get("origin")).toBe("user");
    expect(query.get("note_type")).toBe("annotation");
  });

  it("选择书籍后章节下拉可用并切换章节参数", async () => {
    const mock = installApiMock(baseRoutes());
    renderWithProviders(<NotesPage />);
    await screen.findByText("第一段文字");
    const book = screen.getByLabelText("书") as HTMLSelectElement;
    await userEvent.selectOptions(book, "doc1");
    await waitFor(() => expect(mock.all("GET", "/api/v1/documents/doc1/toc").length).toBeGreaterThan(0));
    const section = screen.getByLabelText("章节") as HTMLSelectElement;
    await waitFor(() => expect(section.disabled).toBe(false));
    await userEvent.selectOptions(section, "s1");
    await waitFor(() => {
      const calls = mock.all("GET", "/api/v1/notes");
      expect(calls.some((call) => call.query.get("section_id") === "s1")).toBe(true);
    });
  });

  it("来源已删除分组单独展示且只读", async () => {
    const routes = baseRoutes([
      {
        method: "GET",
        path: "/api/v1/notes",
        handler: () => ({
          items: [
            makeNote({ id: "n1", status: "active", body_md: "有效笔记" }),
            makeNote({ id: "n2", status: "source_stale", body_md: "过期笔记" }),
          ],
          total: 2,
        }),
      },
    ]);
    installApiMock(routes);
    renderWithProviders(<NotesPage />);
    await screen.findByTestId("note-n1");
    expect(screen.getByRole("heading", { name: "来源已删除" })).toBeTruthy();
    expect(screen.getByText("过期笔记")).toBeTruthy();
    const staleItem = screen.getByTestId("note-n2");
    expect(staleItem.querySelectorAll("button").length).toBe(0);
  });

  it("归档调用 DELETE 并刷新列表", async () => {
    let archived = false;
    const routes = baseRoutes([
      {
        method: "DELETE",
        path: "/api/v1/notes/n1",
        handler: () => {
          archived = true;
          return { note_id: "n1", purged: false, status: "archived" };
        },
      },
    ]);
    installApiMock(routes);
    renderWithProviders(<NotesPage />);
    await screen.findByText("第一段文字");
    await userEvent.click(screen.getByRole("button", { name: "归档" }));
    await waitFor(() => expect(archived).toBe(true));
  });

  it("提升为记忆调用 promote 接口", async () => {
    let promoted: string | null = null;
    const routes = baseRoutes([
      {
        method: "POST",
        path: "/api/v1/notes/n1/promote",
        handler: () => {
          promoted = "n1";
          return {
            id: "mem_1",
            memory_type: "learner_note",
            status: "active",
            payload: { text: "> 第一段文字" },
            evidence: [],
            scope_work_id: "work1",
            scope_document_id: "doc1",
            source_note_id: "n1",
            source_proposal_id: null,
            supersedes_id: null,
            superseded_by: null,
            created_at: null,
            updated_at: null,
          };
        },
      },
    ]);
    installApiMock(routes);
    renderWithProviders(<NotesPage />);
    await screen.findByText("第一段文字");
    await userEvent.click(screen.getByRole("button", { name: "提升为记忆" }));
    await waitFor(() => expect(promoted).toBe("n1"));
  });

  it("编辑笔记提交 PATCH 请求", async () => {
    let patched: unknown = null;
    const routes = baseRoutes([
      {
        method: "PATCH",
        path: "/api/v1/notes/n1",
        handler: (call) => {
          patched = call.body;
          return makeNote({ body_md: "改后的笔记" });
        },
      },
    ]);
    installApiMock(routes);
    renderWithProviders(<NotesPage />);
    await screen.findByText("第一段文字");
    await userEvent.click(screen.getByRole("button", { name: "编辑" }));
    const textarea = await screen.findByRole("textbox");
    await userEvent.clear(textarea);
    await userEvent.type(textarea, "改后的笔记");
    await userEvent.click(screen.getByRole("button", { name: "保存笔记" }));
    await waitFor(() => expect(patched).toMatchObject({ body_md: "改后的笔记" }));
  });

  it("/notes 路由与顶栏入口可用", async () => {
    installApiMock(baseRoutes());
    renderWithProviders(<App />, "/notes");
    expect(await screen.findByRole("heading", { name: "笔记管理" })).toBeTruthy();
    expect(screen.getAllByRole("link", { name: "笔记" }).length).toBeGreaterThan(0);
  });
});
