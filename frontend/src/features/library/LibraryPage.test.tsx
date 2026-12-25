import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import { installApiMock, mockPaths, notFound, type Route } from "../../test/apiMock";
import { makeDocument, makeWork } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import LibraryPage from "./LibraryPage";
import { groupShelfItems, tintFor } from "./shelf";

const baseRoutes: Route[] = [
  { method: "GET", path: mockPaths.health, handler: { status: "ok", database: "ok" } },
  { method: "GET", path: mockPaths.capabilities, handler: { llm: false } },
  { method: "GET", path: mockPaths.works, handler: { items: [makeWork()], next_cursor: null } },
  { method: "GET", path: mockPaths.documents, handler: { items: [makeDocument()] } },
  { method: "GET", path: mockPaths.document("doc1"), handler: makeDocument() },
];

const mobiReadyRoutes: Route[] = [
  ...baseRoutes.filter((route) => route.path !== mockPaths.capabilities),
  {
    method: "GET",
    path: mockPaths.capabilities,
    handler: { llm: false, mobi: true, calibre_path_configured: true },
  },
];

describe("LibraryPage 书架网格", () => {
  it("按作者分区，用封面卡片替代列表行", async () => {
    installApiMock(baseRoutes);
    renderWithProviders(<LibraryPage />, "/library");
    const group = await screen.findByRole("region", { name: "柏拉图 的作品" });
    expect(within(group).getByRole("heading", { name: "柏拉图" })).toBeTruthy();

    const card = within(group).getByRole("link", { name: "阅读 理想国" });
    expect(card.getAttribute("href")).toBe("/read/doc1");
    expect(within(group).getByRole("img", { name: "理想国 封面" })).toBeTruthy();
    expect(within(group).getByText(/3 段/)).toBeTruthy();
    expect(screen.queryByRole("link", { name: "开始阅读" })).toBeNull();
  });

  it("无封面书使用书名占位卡，并在卡片上提供报告与删除操作", async () => {
    installApiMock([
      ...baseRoutes.filter((route) => route.path !== mockPaths.documents),
      {
        method: "GET",
        path: mockPaths.documents,
        handler: { items: [makeDocument({ cover_url: null })] },
      },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    const group = await screen.findByRole("region", { name: "柏拉图 的作品" });
    expect(within(group).queryByRole("img")).toBeNull();
    expect(group.querySelector(".cover-placeholder")).toBeTruthy();

    await userEvent.click(within(group).getByRole("button", { name: "理想国 的解析报告" }));
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.getByText(/解析报告：理想国/)).toBeTruthy();
  });

  it("解析报告在对话框中展示，不再撑开列表", async () => {
    installApiMock(baseRoutes);
    renderWithProviders(<LibraryPage />, "/library");
    const group = await screen.findByRole("region", { name: "柏拉图 的作品" });
    await userEvent.click(within(group).getByRole("button", { name: "理想国 的解析报告" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText(/正文段落/)).toBeTruthy();
    await userEvent.click(within(dialog).getByRole("button", { name: "关闭" }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("上传后仍以真实阶段轮询，完成后出现在书架", async () => {
    let polls = 0;
    const mock = installApiMock([
      ...baseRoutes,
      {
        method: "POST",
        path: mockPaths.imports,
        handler: { job_id: "j1", document_id: "doc2", status: "uploaded", duplicate: false, message: null },
      },
      {
        method: "GET",
        path: `${mockPaths.imports}/j1`,
        handler: () => {
          polls += 1;
          return polls < 3
            ? { ...jobBase, status: "parsing", stage: "parsing" }
            : {
                ...jobBase,
                status: "ready",
                stage: "ready",
                quality: { section_count: 2, block_count: 19, warning_count: 1 },
              };
        },
      },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    await screen.findByRole("link", { name: "阅读 理想国" });

    const user = userEvent.setup();
    const file = new File(["epub-bytes"], "republic.epub", { type: "application/epub+zip" });
    await user.upload(screen.getByTestId("file-input"), file);

    expect(mock.to("POST", mockPaths.imports)?.body).toBeInstanceOf(FormData);
    expect(await screen.findByText(/共 2 章、19 段/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "开始阅读" }).getAttribute("href")).toBe("/read/doc2");
    expect(mock.all("GET", `${mockPaths.imports}/j1`).length).toBe(3);
  });

  it("上传失败给出可操作提示并支持重试", async () => {
    const mock = installApiMock([
      ...baseRoutes,
      {
        method: "POST",
        path: mockPaths.imports,
        handler: { job_id: "j1", document_id: "doc2", status: "uploaded", duplicate: false, message: null },
      },
      {
        method: "GET",
        path: `${mockPaths.imports}/j1`,
        handler: { ...jobBase, status: "failed", stage: "parsing", error_code: "INVALID_EPUB", error_message: "EPUB 结构不完整，无法解析。" },
      },
      {
        method: "POST",
        path: `${mockPaths.imports}/j1/retry`,
        handler: { job_id: "j2", document_id: "doc2", status: "uploaded", stage: "uploaded", progress: 0 },
      },
      { method: "GET", path: `${mockPaths.imports}/j2`, handler: { ...jobBase, job_id: "j2", status: "parsing", stage: "parsing" } },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    const user = userEvent.setup();
    await user.upload(screen.getByTestId("file-input"), new File(["x"], "bad.epub"));

    expect(await screen.findByText("EPUB 结构不完整，无法解析。")).toBeTruthy();
    expect(screen.getByText(/用 Calibre 打开并重新导出/)).toBeTruthy();
    expect(screen.getByText("日志编号：j1")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "重试" }));
    await waitFor(() => expect(mock.to("POST", `${mockPaths.imports}/j1/retry`)).toBeDefined());
    expect(await screen.findByText("正在解析目录与正文")).toBeTruthy();
    expect(screen.getByRole("button", { name: "取消导入" })).toBeTruthy();
  });

  it("重复上传就绪文件不新建导入", async () => {
    const mock = installApiMock([
      ...baseRoutes,
      {
        method: "POST",
        path: mockPaths.imports,
        handler: { job_id: "j9", document_id: "doc1", status: "ready", duplicate: true, message: "该文件已在书库中，未重复导入。" },
      },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    const user = userEvent.setup();
    await user.upload(screen.getByTestId("file-input"), new File(["x"], "same.epub"));
    expect(await screen.findByText("该文件已在书库中，未重复导入。")).toBeTruthy();
    expect(mock.calls.filter((call) => call.path.startsWith(`${mockPaths.imports}/`))).toHaveLength(0);
  });

  it("取消导入后不再显示取消按钮", async () => {
    let cancelled = false;
    installApiMock([
      ...baseRoutes,
      {
        method: "POST",
        path: mockPaths.imports,
        handler: { job_id: "j1", document_id: "doc2", status: "uploaded", duplicate: false, message: null },
      },
      {
        method: "GET",
        path: `${mockPaths.imports}/j1`,
        handler: () => (cancelled ? { ...jobBase, status: "cancelling", stage: "cancelling" } : { ...jobBase, status: "parsing", stage: "parsing" }),
      },
      {
        method: "DELETE",
        path: `${mockPaths.imports}/j1`,
        handler: () => {
          cancelled = true;
          return { job_id: "j1", document_id: "doc2", status: "cancelling", stage: "cancelling", progress: 30 };
        },
      },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    const user = userEvent.setup();
    await user.upload(screen.getByTestId("file-input"), new File(["x"], "book.epub"));
    await user.click(await screen.findByRole("button", { name: "取消导入" }));
    expect(await screen.findByText("正在取消，等待当前阶段结束…")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "取消导入" })).toBeNull();
  });

  it("删除需二次确认，且默认保留源文件", async () => {
    const mock = installApiMock([
      ...baseRoutes,
      {
        method: "DELETE",
        path: mockPaths.document("doc1"),
        handler: { document_id: "doc1", deleted: true, source_deleted: false, partial: false, warnings: ["索引清理尚未实现"], already_deleted: false, log_id: "del_1" },
      },
      { method: "GET", path: mockPaths.works, handler: { items: [], next_cursor: null } },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "删除 理想国" }));
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.getByText(/笔记不会被删除/)).toBeTruthy();
    expect(mock.all("DELETE", mockPaths.document("doc1"))).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "确认删除" }));
    await waitFor(() => expect(mock.all("DELETE", mockPaths.document("doc1"))).toHaveLength(1));
    expect(mock.to("DELETE", mockPaths.document("doc1"))?.query.get("delete_source")).toBe("false");
    expect(await screen.findByText(/已删除。提示：索引清理尚未实现/)).toBeTruthy();
  });

  it("未配置 Calibre 时只显示 EPUB 上传并给出降级提示", async () => {
    installApiMock([
      ...baseRoutes.filter((route) => route.path !== mockPaths.capabilities),
      {
        method: "GET",
        path: mockPaths.capabilities,
        handler: { llm: false, mobi: false, calibre_path_configured: false },
      },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    const button = await screen.findByRole("button", { name: "上传 EPUB" });
    expect(button).toBeTruthy();
    expect((await screen.findByTestId("mobi-capability-hint")).textContent).toContain(
      "未配置 Calibre",
    );
    const input = screen.getByTestId("file-input");
    expect(input.getAttribute("accept")).not.toContain(".mobi");
  });

  it("已配置路径但不可执行时提示检查路径", async () => {
    installApiMock([
      ...baseRoutes.filter((route) => route.path !== mockPaths.capabilities),
      {
        method: "GET",
        path: mockPaths.capabilities,
        handler: { llm: false, mobi: false, calibre_path_configured: true },
      },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    expect((await screen.findByTestId("mobi-capability-hint")).textContent).toContain(
      "不可执行",
    );
  });

  it("Calibre 可用时接受 MOBI 上传", async () => {
    installApiMock(mobiReadyRoutes);
    renderWithProviders(<LibraryPage />, "/library");
    const button = await screen.findByRole("button", { name: "上传 EPUB / MOBI" });
    expect(button).toBeTruthy();
    expect(screen.getByTestId("file-input").getAttribute("accept")).toContain(".mobi");
    expect(screen.queryByTestId("mobi-capability-hint")).toBeNull();
  });

  it.each([
    ["CONVERTER_UNAVAILABLE", /CALIBRE_CONVERTER_PATH/],
    ["CONVERSION_FAILED", /Calibre 转换失败/],
    ["DRM_PROTECTED", /DRM 保护/],
  ])("转换类错误码 %s 给出可操作提示", async (errorCode, hint) => {
    installApiMock([
      ...mobiReadyRoutes,
      {
        method: "POST",
        path: mockPaths.imports,
        handler: { job_id: "j1", document_id: "doc2", status: "uploaded", duplicate: false, message: null },
      },
      {
        method: "GET",
        path: `${mockPaths.imports}/j1`,
        handler: { ...jobBase, status: "failed", stage: "converting", error_code: errorCode, error_message: "导入失败。" },
      },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    const user = userEvent.setup();
    // 等 capabilities 返回后再上传，否则 input 的 accept 仍只有 .epub（userEvent 会过滤）
    await screen.findByRole("button", { name: "上传 EPUB / MOBI" });
    await user.upload(screen.getByTestId("file-input"), new File(["mobi"], "book.mobi"));
    expect(await screen.findByText(hint)).toBeTruthy();
  });

  it("解析报告展示 MOBI 转换链与转换器版本", async () => {
    const detail = makeDocument({
      file_format: "mobi",
      conversion_chain: {
        converter: "calibre",
        converter_version: "ebook-convert (calibre 8.5.0)",
        chain: [{ from: "mobi", to: "epub" }],
        warnings: ["未能读取转换器版本（--version 失败）。"],
      },
    });
    installApiMock([
      ...baseRoutes.filter((route) => route.path !== mockPaths.document("doc1")),
      { method: "GET", path: mockPaths.document("doc1"), handler: detail },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    const group = await screen.findByRole("region", { name: "柏拉图 的作品" });
    await userEvent.click(within(group).getByRole("button", { name: "理想国 的解析报告" }));
    const chain = await screen.findByTestId("conversion-chain");
    expect(chain.textContent).toContain("mobi → epub");
    expect(chain.textContent).toContain("calibre 8.5.0");
    expect(chain.textContent).toContain("未能读取转换器版本");
  });

  it("解析报告在 degraded 时提供重建索引入口并展示结果", async () => {
    const degraded = makeDocument({
      quality: {
        ...makeDocument().quality,
        index_status: "degraded",
        exact_index_status: "degraded",
      },
      quality_report: {
        ...makeDocument().quality_report,
        index_status: "degraded",
        exact_index_status: "degraded",
      },
    });
    const mock = installApiMock([
      ...baseRoutes.filter((route) => route.path !== mockPaths.document("doc1")),
      { method: "GET", path: mockPaths.document("doc1"), handler: degraded },
      {
        method: "POST",
        path: "/api/v1/documents/doc1/reindex",
        handler: {
          document_id: "doc1",
          status: "ready",
          row_count: 19,
          tokenizer: "cjk-bigram",
          rebuilt_at: null,
          semantic_index_status: "not_configured",
          semantic_row_count: 0,
        },
      },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    const group = await screen.findByRole("region", { name: "柏拉图 的作品" });
    await userEvent.click(within(group).getByRole("button", { name: "理想国 的解析报告" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      (await within(dialog).findAllByText(/构建失败，精确检索不可用；原文仍可阅读/)).length,
    ).toBeGreaterThan(0);
    await userEvent.click(within(dialog).getByRole("button", { name: "重建索引" }));
    await waitFor(() =>
      expect(mock.to("POST", "/api/v1/documents/doc1/reindex")).toBeDefined(),
    );
    expect(await within(dialog).findByText(/索引已重建：ready（19 段）/)).toBeTruthy();
  });

  it("后端不可用时禁用上传并给出提示", async () => {
    installApiMock([
      { method: "GET", path: mockPaths.health, handler: notFound("SERVICE_DOWN", "服务不可用。") },
      { method: "GET", path: mockPaths.works, handler: notFound("SERVICE_DOWN", "服务不可用。") },
      { method: "GET", path: mockPaths.documents, handler: notFound("SERVICE_DOWN", "服务不可用。") },
    ]);
    renderWithProviders(<LibraryPage />, "/library");
    expect((await screen.findAllByRole("alert")).length).toBeGreaterThan(0);
    const upload = screen.getByRole("button", { name: "上传 EPUB" }) as HTMLButtonElement;
    expect(upload.disabled).toBe(true);
  });
});

describe("书架分组纯函数", () => {
  it("按作者分组并把多个版本各放一张卡", () => {
    const work = makeWork({ title: "理想国", document_ids: ["doc1", "doc2"] });
    const byId = new Map([
      ["doc1", makeDocument({ id: "doc1", translator: null })],
      ["doc2", makeDocument({ id: "doc2", translator: "王太庆" })],
    ]);
    const groups = groupShelfItems([work], byId);
    expect(groups).toHaveLength(1);
    expect(groups[0].items.map((item) => item.document.translator)).toEqual([null, "王太庆"]);
  });

  it("占位色对同一书名稳定", () => {
    expect(tintFor("理想国")).toBe(tintFor("理想国"));
    expect(tintFor("理想国")).not.toBe("invalid");
  });
});

const jobBase = {
  job_id: "j1",
  document_id: "doc2",
  status: "uploaded",
  stage: "uploaded",
  progress: 0,
  error_code: null,
  error_message: null,
  log_id: "j1",
  duplicate: false,
  quality: null,
  warnings: [],
  created_at: null,
  updated_at: null,
};
