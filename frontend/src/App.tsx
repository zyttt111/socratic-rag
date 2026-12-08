import { useEffect, useState } from "react";

type Health = {
  status: string;
  database: string;
  migrations: string;
  data_dir_writable: boolean;
  frontend_built: boolean;
};

type Capabilities = {
  epub: boolean;
  mobi: boolean;
  llm: boolean;
  embedding: boolean;
  exact_index: string;
  vector_index: string;
};

async function getJson<T>(path: string): Promise<T> {
  const res = await fetch(path, { headers: { accept: "application/json" } });
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    const message = body?.error?.message ?? `HTTP ${res.status}`;
    throw new Error(message);
  }
  return res.json() as Promise<T>;
}

export default function App() {
  const [health, setHealth] = useState<Health | null>(null);
  const [caps, setCaps] = useState<Capabilities | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    Promise.all([getJson<Health>("/api/v1/health"), getJson<Capabilities>("/api/v1/capabilities")])
      .then(([h, c]) => {
        setHealth(h);
        setCaps(c);
      })
      .catch((e: Error) => setError(e.message));
  }, []);

  return (
    <main className="shell">
      <header>
        <h1>philosophy-reader</h1>
        <p className="sub">本地优先的哲学原著精读 · 证据可回跳 · 记忆需确认</p>
      </header>

      {error && <p className="error">无法连接后端：{error}</p>}

      {health && (
        <section>
          <h2>运行状态</h2>
          <ul>
            <li>服务：{health.status}</li>
            <li>数据库：{health.database}</li>
            <li>迁移版本：{health.migrations}</li>
            <li>数据目录可写：{health.data_dir_writable ? "是" : "否"}</li>
          </ul>
        </section>
      )}

      {caps && (
        <section>
          <h2>能力</h2>
          <ul>
            <li>EPUB 导入：{caps.epub ? "可用" : "不可用"}</li>
            <li>MOBI（Calibre）：{caps.mobi ? "可用" : "未配置"}</li>
            <li>模型：{caps.llm ? "已配置" : "未配置"}</li>
            <li>Embedding：{caps.embedding ? "已配置" : "未配置"}</li>
            <li>
              索引：{caps.exact_index} + {caps.vector_index}
            </li>
          </ul>
        </section>
      )}

      <section>
        <h2>骨架状态</h2>
        <p>
          书库、阅读器、学习会话与记忆页将在 Gate A-D 中逐步接入。当前只验证前后端连通、
          健康检查与选区偏移模块。
        </p>
      </section>
    </main>
  );
}
