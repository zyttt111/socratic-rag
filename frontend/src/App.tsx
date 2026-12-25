import { Link, Navigate, Route, Routes } from "react-router-dom";

import { errorText } from "./api/client";
import { useCapabilities, useHealth, useSettings } from "./api/queries";
import ConceptsPage from "./features/memory/ConceptsPage";
import MemoriesPage from "./features/memory/MemoriesPage";
import LibraryPage from "./features/library/LibraryPage";
import NotesPage from "./features/notes/NotesPage";
import ReaderPage from "./features/reader/ReaderPage";
import SettingsPage from "./features/settings/SettingsPage";
import RunTracePage from "./features/study/RunTracePage";
import StudyPage from "./features/study/StudyPage";
import { useReaderStore } from "./features/reader/readerStore";

function NotFound() {
  return (
    <main className="reader-message">
      <h1>页面不存在</h1>
      <Link className="button" to="/library">
        返回书库
      </Link>
    </main>
  );
}

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/" element={<Navigate to="/library" replace />} />
      <Route path="/library" element={<LibraryPage />} />
      <Route path="/read/:documentId" element={<ReaderPage />} />
      <Route path="/study" element={<StudyPage />} />
      <Route path="/memories" element={<MemoriesPage />} />
      <Route path="/concepts" element={<ConceptsPage />} />
      <Route path="/notes" element={<NotesPage />} />
      <Route path="/settings" element={<SettingsPage />} />
      <Route path="/runs/:runId" element={<RunTracePage />} />
      <Route path="*" element={<NotFound />} />
    </Routes>
  );
}

/** 底部状态（spec 15.2）：服务、模型与索引能力、隐私模式、当前位置。信息如实来自后端。 */
function StatusBar() {
  const health = useHealth();
  const caps = useCapabilities();
  const settings = useSettings();
  const anchor = useReaderStore((state) => state.anchor);
  const sectionId = useReaderStore((state) => state.sectionId);
  const sendingMode = settings.data?.data_sending_mode;

  return (
    <footer className="statusbar">
      <span data-testid="status-service">
        {health.isError
          ? "本地服务：未连接"
          : health.data
            ? `本地服务：${health.data.status === "ok" ? "正常" : "降级"} · 数据库：${
                health.data.database === "ok" ? "正常" : "异常"
              }`
            : "本地服务：检测中…"}
      </span>
      <span>
        模型：{caps.data?.llm ? "已配置" : "未配置（不影响阅读与笔记）"} · Embedding：
        {caps.data?.embedding ? "已配置" : "未配置"}
      </span>
      <span data-testid="status-privacy">
        隐私：
        {sendingMode === "cloud_enabled"
          ? "含云端模型调用"
          : sendingMode === "local_only"
            ? "仅本地"
            : "未知"}
      </span>
      <span>
        索引：{caps.data ? `${caps.data.exact_index} + ${caps.data.vector_index}` : "未知"}
      </span>
      <span>
        {health.isError ? (
          <span className="error">{errorText(health.error)}</span>
        ) : (
          <span className="muted">书籍解析、笔记与记忆均保存在本机</span>
        )}
      </span>
      {sectionId ? (
        <span data-testid="status-position">
          当前章节已打开{anchor ? "，当前段落已设定" : ""}
        </span>
      ) : null}
    </footer>
  );
}

export default function App() {
  return (
    <div className="app">
      <header className="topbar">
        <Link to="/library" className="brand">
          philosophy-reader
        </Link>
        <nav aria-label="主导航">
          <Link to="/library">书库</Link>
          <Link to="/study">对比</Link>
          <Link to="/memories">记忆</Link>
          <Link to="/concepts">概念</Link>
          <Link to="/notes">笔记</Link>
          <Link to="/settings">设置</Link>
        </nav>
      </header>
      <div className="app-main">
        <AppRoutes />
      </div>
      <StatusBar />
    </div>
  );
}
