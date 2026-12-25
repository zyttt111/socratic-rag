import { useState } from "react";

import { errorText } from "../../api/client";
import {
  useDocuments,
  useReindexDocument,
  useSettings,
  useUpdateSettings,
} from "../../api/queries";
import type { DocumentSummary, SettingsUpdateInput, SettingsView } from "../../api/types";

const PROVIDER_OPTIONS = [
  { value: "", label: "未配置" },
  { value: "openai", label: "openai（OpenAI 兼容协议）" },
  { value: "anthropic", label: "anthropic" },
];

const SENDING_LABELS: Record<string, string> = {
  local: "本地",
  cloud: "云端（按当前配置）",
  not_configured: "未配置",
};

const MODE_LABELS: Record<string, string> = {
  local_only: "仅本地处理（未配置云端模型）",
  cloud_enabled: "包含云端模型调用",
};

const INDEX_LABELS: Record<string, string> = {
  pending: "尚未建立",
  ready: "已建立",
  degraded: "构建失败（精确检索不可用，原文仍可阅读）",
};

interface FormState {
  model_provider: string;
  model_name: string;
  model_base_url: string;
  model_api_key: string;
  embedding_provider: string;
  embedding_model: string;
  embedding_base_url: string;
  embedding_api_key: string;
  embedding_dim: string;
  calibre_converter_path: string;
}

function formFrom(settings: SettingsView): FormState {
  return {
    model_provider: settings.model_provider ?? "",
    model_name: settings.model_name ?? "",
    model_base_url: settings.model_base_url ?? "",
    model_api_key: "",
    embedding_provider: settings.embedding_provider ?? "",
    embedding_model: settings.embedding_model ?? "",
    embedding_base_url: settings.embedding_base_url ?? "",
    embedding_api_key: "",
    embedding_dim: String(settings.embedding_dim),
    calibre_converter_path: settings.calibre_converter_path ?? "",
  };
}

/**
 * 计算 PUT /settings 的请求体：只发有变化的字段；
 * 密钥留空 = 不修改（省略），输入新值 = 写入；用户点击「清除」显式发 null。
 */
export function buildSettingsUpdate(
  initial: SettingsView,
  form: FormState,
  cleared: { model_api_key?: boolean; embedding_api_key?: boolean },
): Partial<SettingsUpdateInput> {
  const before = formFrom(initial);
  const body: Partial<SettingsUpdateInput> = {};
  const textFields = [
    "model_provider",
    "model_name",
    "model_base_url",
    "embedding_provider",
    "embedding_model",
    "embedding_base_url",
    "calibre_converter_path",
  ] as const;
  for (const field of textFields) {
    if (form[field] !== before[field]) {
      body[field] = form[field];
    }
  }
  if (form.embedding_dim !== before.embedding_dim) {
    const parsed = Number(form.embedding_dim);
    body.embedding_dim = Number.isFinite(parsed) ? parsed : 0;  // 非法输入交给后端 422
  }
  for (const field of ["model_api_key", "embedding_api_key"] as const) {
    if (cleared[field]) {
      body[field] = null;
    } else if (form[field].trim() !== "") {
      body[field] = form[field];
    }
  }
  return body;
}

function ProviderForm({
  settings,
  kind,
}: {
  settings: SettingsView;
  kind: "model" | "embedding";
}) {
  const update = useUpdateSettings();
  const [form, setForm] = useState<FormState>(() => formFrom(settings));
  const [clearedKey, setClearedKey] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  const prefix = kind === "model" ? "model" : "embedding";
  const keyField = kind === "model" ? "model_api_key" : "embedding_api_key";
  const keyConfigured =
    kind === "model" ? settings.model_api_key_configured : settings.embedding_api_key_configured;
  const provider = form[`${prefix}_provider` as "model_provider" | "embedding_provider"];

  const save = () => {
    setNotice(null);
    const body = buildSettingsUpdate(settings, form, { [keyField]: clearedKey });
    if (Object.keys(body).length === 0) {
      setNotice("没有需要保存的修改。");
      return;
    }
    update.mutate(body, {
      onSuccess: (updated) => {
        if (updated) {
          setForm(formFrom(updated));
        }
        setClearedKey(false);
        setNotice("已保存。");
      },
    });
  };

  return (
    <section className="settings-section" aria-label={kind === "model" ? "LLM 配置" : "Embedding 配置"}>
      <h2>{kind === "model" ? "LLM 生成" : "Embedding（语义检索）"}</h2>
      <label>
        Provider
        <select
          value={provider}
          onChange={(event) => setForm({ ...form, [`${prefix}_provider`]: event.target.value })}
        >
          {PROVIDER_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>
      <label>
        模型名
        <input
          value={form[`${prefix}_name` as "model_name" | "embedding_model"]}
          onChange={(event) => setForm({ ...form, [`${prefix}_name`]: event.target.value })}
        />
      </label>
      <label>
        Base URL（留空使用默认端点）
        <input
          value={form[`${prefix}_base_url` as "model_base_url" | "embedding_base_url"]}
          placeholder="例如 http://127.0.0.1:11434/v1"
          onChange={(event) => setForm({ ...form, [`${prefix}_base_url`]: event.target.value })}
        />
      </label>
      <label>
        {kind === "model" ? "API Key" : "Embedding API Key"}
        <input
          type="password"
          autoComplete="off"
          value={form[keyField]}
          placeholder={keyConfigured ? "已配置；留空不修改" : "未配置"}
          onChange={(event) => setForm({ ...form, [keyField]: event.target.value })}
        />
      </label>
      {keyConfigured ? (
        <label className="memory-check">
          <input
            type="checkbox"
            checked={clearedKey}
            onChange={(event) => setClearedKey(event.target.checked)}
          />
          清除已保存的密钥（保存后回退环境变量）
        </label>
      ) : null}
      {kind === "embedding" ? (
        <label>
          向量维度
          <input
            value={form.embedding_dim}
            inputMode="numeric"
            onChange={(event) => setForm({ ...form, embedding_dim: event.target.value })}
          />
        </label>
      ) : null}
      <div className="settings-actions">
        <button type="button" className="button" disabled={update.isPending} onClick={save}>
          {update.isPending ? "正在保存…" : kind === "model" ? "保存 LLM 配置" : "保存 Embedding 配置"}
        </button>
        {notice ? <span className="muted">{notice}</span> : null}
      </div>
      {update.error ? (
        <p className="error" role="alert">
          保存失败：{errorText(update.error)}
        </p>
      ) : null}
    </section>
  );
}

function CalibreSection({ settings }: { settings: SettingsView }) {
  const update = useUpdateSettings();
  const [path, setPath] = useState(settings.calibre_converter_path ?? "");
  const [notice, setNotice] = useState<string | null>(null);

  const save = () => {
    if (path === (settings.calibre_converter_path ?? "")) {
      setNotice("路径未变化。");
      return;
    }
    setNotice(null);
    update.mutate(
      { calibre_converter_path: path },
      {
        onSuccess: () => setNotice("已保存。"),
      },
    );
  };

  return (
    <section className="settings-section" aria-label="Calibre 配置">
      <h2>Calibre（MOBI 转换）</h2>
      <label>
        ebook-convert 可执行文件路径
        <input
          value={path}
          placeholder="留空表示未配置；可写绝对路径"
          onChange={(event) => setPath(event.target.value)}
        />
      </label>
      <p className="muted" data-testid="calibre-status">
        当前能力：{settings.calibre_configured ? "路径已填写" : "未配置"}
        {settings.calibre_configured ? "（保存后由 /capabilities 判定是否可执行）" : "，MOBI 导入不可用；EPUB 不受影响"}
      </p>
      <div className="settings-actions">
        <button type="button" className="button" disabled={update.isPending} onClick={save}>
          {update.isPending ? "正在保存…" : "保存 Calibre 路径"}
        </button>
        {notice ? <span className="muted">{notice}</span> : null}
      </div>
      {update.error ? (
        <p className="error" role="alert">
          保存失败：{errorText(update.error)}
        </p>
      ) : null}
    </section>
  );
}

function IndexSection({ settings }: { settings: SettingsView }) {
  const documentsQuery = useDocuments();
  const reindex = useReindexDocument();
  const [lastResult, setLastResult] = useState<string | null>(null);
  const documents: DocumentSummary[] = documentsQuery.data ?? [];

  const run = (document: DocumentSummary) => {
    setLastResult(null);
    reindex.mutate(document.id, {
      onSuccess: (result) => {
        if (!result) return;
        setLastResult(
          `${document.work_title ?? document.id}：精确索引 ${result.status}（${result.row_count} 段），语义索引 ${result.semantic_index_status}（${result.semantic_row_count} 段）`,
        );
      },
    });
  };

  return (
    <section className="settings-section" aria-label="索引配置">
      <h2>索引</h2>
      <p className="muted">
        精确索引：SQLite FTS5（CJK 2-gram）；语义索引：
        {settings.embedding_provider ? `已配置 ${settings.embedding_model ?? ""}` : "未配置 Embedding"}
      </p>
      {documentsQuery.isPending ? <p className="muted">正在读取文档…</p> : null}
      {documentsQuery.error ? (
        <p className="error" role="alert">
          无法读取文档列表：{errorText(documentsQuery.error)}
        </p>
      ) : null}
      {documents.length === 0 && !documentsQuery.isPending ? (
        <p className="empty-state">书库还没有文档。</p>
      ) : (
        <ul className="settings-doc-list">
          {documents.map((document) => (
            <li key={document.id} className="settings-doc-row">
              <span>{document.work_title ?? document.id}</span>
              <span className="badge">
                精确索引：{INDEX_LABELS[document.quality.exact_index_status] ?? document.quality.exact_index_status}
              </span>
              <button
                type="button"
                className="button"
                disabled={reindex.isPending || document.status !== "ready"}
                onClick={() => run(document)}
              >
                {reindex.isPending ? "正在重建…" : "重建索引"}
              </button>
            </li>
          ))}
        </ul>
      )}
      {lastResult ? (
        <p className="muted" role="status">
          {lastResult}
        </p>
      ) : null}
      {reindex.error ? (
        <p className="error" role="alert">
          重建失败：{errorText(reindex.error)}
        </p>
      ) : null}
    </section>
  );
}

/** 设置页（M21，spec 15.1 / 16.5 / 14.2）：Provider、隐私与数据去向、Calibre、索引配置。 */
export default function SettingsPage() {
  const settingsQuery = useSettings();
  if (settingsQuery.isPending) {
    return (
      <main className="page settings-page">
        <h1>设置</h1>
        <p className="muted">正在读取设置…</p>
      </main>
    );
  }
  if (settingsQuery.isError || !settingsQuery.data) {
    return (
      <main className="page settings-page">
        <h1>设置</h1>
        <p className="error" role="alert">
          无法读取设置：{errorText(settingsQuery.error)}
        </p>
      </main>
    );
  }
  const settings = settingsQuery.data;
  const sending = settings.data_sending;
  return (
    <main className="page settings-page">
      <h1>设置</h1>
      <p className="muted">
        设置保存在本机 <code>data/settings.json</code>（权限 0600），不会上传或导出；密钥只在本机保存且永不回显。
      </p>

      <section className="settings-section" aria-label="隐私与数据去向">
        <h2>隐私与数据去向</h2>
        <p data-testid="data-sending-mode">
          数据发送模式：{MODE_LABELS[settings.data_sending_mode] ?? settings.data_sending_mode}
        </p>
        <dl className="report-summary">
          <div>
            <dt>书籍解析</dt>
            <dd>{SENDING_LABELS[sending.book_parsing] ?? sending.book_parsing}</dd>
          </div>
          <div>
            <dt>FTS／向量存储</dt>
            <dd>{SENDING_LABELS[sending.index_storage] ?? sending.index_storage}</dd>
          </div>
          <div>
            <dt>Embedding</dt>
            <dd>{SENDING_LABELS[sending.embedding] ?? sending.embedding}</dd>
          </div>
          <div>
            <dt>LLM 生成</dt>
            <dd>{SENDING_LABELS[sending.llm] ?? sending.llm}</dd>
          </div>
          <div>
            <dt>记忆与导出</dt>
            <dd>{SENDING_LABELS[sending.memory_and_export] ?? sending.memory_and_export}</dd>
          </div>
        </dl>
        <p className="muted">云端模式下只发送完成当前任务所需的文本，不默认发送整本书。</p>
      </section>

      <ProviderForm settings={settings} kind="model" />
      <ProviderForm settings={settings} kind="embedding" />
      <CalibreSection settings={settings} />
      <IndexSection settings={settings} />
    </main>
  );
}
