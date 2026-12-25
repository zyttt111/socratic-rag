import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import App from "../../App";
import { installApiMock, type Route } from "../../test/apiMock";
import { renderWithProviders } from "../../test/render";
import SettingsPage, { buildSettingsUpdate } from "./SettingsPage";
import type { SettingsView } from "../../api/types";

function makeSettings(extra: Record<string, unknown> = {}): SettingsView {
  return {
    app_host: "127.0.0.1",
    app_port: 8000,
    app_data_dir: "/tmp/data",
    app_log_level: "INFO",
    calibre_configured: false,
    calibre_converter_path: "",
    model_provider: null,
    model_name: null,
    model_base_url: "",
    model_api_key_configured: false,
    embedding_provider: null,
    embedding_model: null,
    embedding_base_url: "",
    embedding_api_key_configured: false,
    embedding_dim: 1536,
    embedding_batch_size: 64,
    agent_max_steps: 8,
    agent_max_tool_failures: 3,
    retrieval_limit: 8,
    retrieval_rrf_k: 60,
    study_graph_enabled: false,
    data_sending_mode: "local_only",
    data_sending: {
      book_parsing: "local",
      index_storage: "local",
      llm: "not_configured",
      embedding: "not_configured",
      memory_and_export: "local",
    },
    ...extra,
  } as SettingsView;
}

function makeDocument(extra: Record<string, unknown> = {}) {
  return {
    id: "doc1",
    work_id: "work1",
    work_title: "理想国",
    author_key: "plato",
    author_name: "Plato",
    edition_id: "ed1",
    translator: null,
    file_format: "epub",
    parser_version: "epub-m2/1",
    status: "ready",
    cover_url: null,
    quality: {
      block_count: 3,
      section_count: 2,
      author_resolution: "ok",
      note_role_resolution: "ok",
      index_status: "ready",
      exact_index_status: "ready",
      warning_count: 0,
    },
    created_at: null,
    updated_at: null,
    ...extra,
  };
}

const EMPTY_CAPS = {
  epub: true,
  mobi: false,
  calibre_path_configured: false,
  embedding: false,
  embedding_model: null,
  embedding_dim: 1536,
  semantic_index_status: "not_configured",
  llm: false,
  vector_index: "numpy",
  exact_index: "fts5",
};

const HEALTH = {
  status: "ok",
  database: "ok",
  migrations: "0008",
  data_dir_writable: true,
  frontend_built: true,
  sqlite_version: "3.45",
};

function baseRoutes(settings = makeSettings(), extra: Route[] = []): Route[] {
  const base: Route[] = [
    { method: "GET", path: "/api/v1/settings", handler: settings },
    { method: "GET", path: "/api/v1/documents", handler: { items: [makeDocument()] } },
    { method: "GET", path: "/api/v1/capabilities", handler: EMPTY_CAPS },
    { method: "GET", path: "/api/v1/health", handler: HEALTH },
  ];
  return [...base, ...extra];
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("M21 设置页", () => {
  it("展示隐私与数据去向五行和当前模式", async () => {
    installApiMock(baseRoutes());
    renderWithProviders(<SettingsPage />);
    expect(await screen.findByTestId("data-sending-mode").then((el) => el.textContent)).toContain("仅本地");
    const privacy = screen.getByRole("region", { name: "隐私与数据去向" });
    expect(privacy.textContent).toContain("书籍解析");
    expect(privacy.textContent).toContain("FTS／向量存储");
    expect(privacy.textContent).toContain("Embedding");
    expect(privacy.textContent).toContain("LLM 生成");
    expect(privacy.textContent).toContain("记忆与导出");
  });

  it("云端模式显示「包含云端模型调用」", async () => {
    const settings = makeSettings({
      model_provider: "openai",
      model_name: "gpt",
      data_sending_mode: "cloud_enabled",
      data_sending: {
        book_parsing: "local",
        index_storage: "local",
        llm: "cloud",
        embedding: "not_configured",
        memory_and_export: "local",
      },
    });
    installApiMock(baseRoutes(settings));
    renderWithProviders(<SettingsPage />);
    expect(await screen.findByTestId("data-sending-mode")).toBeTruthy();
    expect(screen.getByTestId("data-sending-mode").textContent).toContain("包含云端模型调用");
  });

  it("保存只发送有变化的字段，密钥输入才发送", async () => {
    let saved: unknown = null;
    const updated = makeSettings({ model_provider: "openai", model_name: "gpt-4o" });
    installApiMock(
      baseRoutes(makeSettings(), [
        {
          method: "PUT",
          path: "/api/v1/settings",
          handler: (call) => {
            saved = call.body;
            return updated;
          },
        },
      ]),
    );
    renderWithProviders(<SettingsPage />);
    const section = await screen.findByRole("region", { name: "LLM 配置" });
    const user = userEvent.setup();
    await user.selectOptions(within(section).getByLabelText(/Provider/), "openai");
    await user.type(within(section).getByLabelText("模型名"), "gpt-4o");
    await user.type(within(section).getByLabelText("API Key"), "sk-new-secret");
    await user.click(within(section).getByRole("button", { name: "保存 LLM 配置" }));
    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toEqual({
      model_provider: "openai",
      model_name: "gpt-4o",
      model_api_key: "sk-new-secret",
    });
  });

  it("未配置密钥时不预填，已配置密钥显示占位说明且留空不发送", async () => {
    let saved: unknown = null;
    const configured = makeSettings({
      model_provider: "openai",
      model_name: "gpt",
      model_api_key_configured: true,
    });
    installApiMock(
      baseRoutes(configured, [
        {
          method: "PUT",
          path: "/api/v1/settings",
          handler: (call) => {
            saved = call.body;
            return { ...configured, model_name: "gpt-5" };
          },
        },
      ]),
    );
    renderWithProviders(<SettingsPage />);
    const section = await screen.findByRole("region", { name: "LLM 配置" });
    const keyInput = within(section).getByLabelText("API Key") as HTMLInputElement;
    expect(keyInput.value).toBe("");
    expect(keyInput.placeholder).toContain("已配置");
    const user = userEvent.setup();
    await user.clear(within(section).getByLabelText("模型名"));
    await user.type(within(section).getByLabelText("模型名"), "gpt-5");
    await user.click(within(section).getByRole("button", { name: "保存 LLM 配置" }));
    await waitFor(() => expect(saved).toEqual({ model_name: "gpt-5" }));
  });

  it("Calibre 路径保存并展示当前能力状态", async () => {
    let saved: unknown = null;
    const configured = makeSettings({ calibre_configured: true, calibre_converter_path: "/opt/ebook-convert" });
    installApiMock(
      baseRoutes(makeSettings(), [
        {
          method: "PUT",
          path: "/api/v1/settings",
          handler: (call) => {
            saved = call.body;
            return configured;
          },
        },
      ]),
    );
    renderWithProviders(<SettingsPage />);
    const section = await screen.findByRole("region", { name: "Calibre 配置" });
    expect(screen.getByTestId("calibre-status").textContent).toContain("未配置");
    const user = userEvent.setup();
    await user.type(within(section).getByLabelText(/ebook-convert/), "/opt/ebook-convert");
    await user.click(within(section).getByRole("button", { name: "保存 Calibre 路径" }));
    await waitFor(() => expect(saved).toEqual({ calibre_converter_path: "/opt/ebook-convert" }));
  });

  it("重建索引调用 reindex 并展示结果", async () => {
    const mock = installApiMock(
      baseRoutes(makeSettings(), [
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
      ]),
    );
    renderWithProviders(<SettingsPage />);
    const section = await screen.findByRole("region", { name: "索引配置" });
    expect(await within(section).findByText("理想国")).toBeTruthy();
    expect(section.textContent).toContain("精确索引：已建立");
    const user = userEvent.setup();
    await user.click(within(section).getByRole("button", { name: "重建索引" }));
    await waitFor(() => expect(mock.to("POST", "/api/v1/documents/doc1/reindex")).toBeDefined());
    expect(await screen.findByText(/精确索引 ready（19 段）/)).toBeTruthy();
  });

  it("保存失败显示错误信息", async () => {
    installApiMock(
      baseRoutes(makeSettings(), [
        {
          method: "PUT",
          path: "/api/v1/settings",
          handler: { status: 422, body: { error: { code: "INVALID_ARGUMENTS", message: "参数不合法", request_id: "r" } } },
        },
      ]),
    );
    renderWithProviders(<SettingsPage />);
    const section = await screen.findByRole("region", { name: "Calibre 配置" });
    const user = userEvent.setup();
    await user.type(within(section).getByLabelText(/ebook-convert/), "/bad/path");
    await user.click(within(section).getByRole("button", { name: "保存 Calibre 路径" }));
    expect(await within(section).findByRole("alert")).toBeTruthy();
  });

  it("/settings 路由、顶栏入口与状态栏隐私模式可用", async () => {
    installApiMock(baseRoutes());
    renderWithProviders(<App />, "/settings");
    expect(await screen.findByRole("heading", { name: "设置" })).toBeTruthy();
    expect(screen.getAllByRole("link", { name: "设置" }).length).toBeGreaterThan(0);
    expect(await screen.findByTestId("status-privacy")).toBeTruthy();
    expect(screen.getByTestId("status-privacy").textContent).toContain("仅本地");
    expect(screen.queryByText(/检索在后续版本接入/)).toBeNull();
  });
});

describe("buildSettingsUpdate", () => {
  it("只包含变化的字段，清除密钥发 null", () => {
    const initial = makeSettings();
    const form = {
      model_provider: "",
      model_name: "changed",
      model_base_url: "",
      model_api_key: "",
      embedding_provider: "",
      embedding_model: "",
      embedding_base_url: "",
      embedding_api_key: "sk-new",
      embedding_dim: "1536",
      calibre_converter_path: "",
    };
    const body = buildSettingsUpdate(initial, form, { embedding_api_key: false });
    expect(body).toEqual({ model_name: "changed", embedding_api_key: "sk-new" });
    const cleared = buildSettingsUpdate(initial, { ...form, embedding_api_key: "" }, { embedding_api_key: true });
    expect(cleared).toEqual({ model_name: "changed", embedding_api_key: null });
  });
});
