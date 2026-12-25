import { useState } from "react";

import { errorText } from "../../api/client";
import {
  useMemories,
  useReviseMemory,
  useRevokeMemory,
  useWorks,
} from "../../api/queries";
import type { Memory } from "../../api/types";
import {
  MEMORY_STATUS_LABELS,
  MEMORY_TYPE_LABELS,
  memorySummary,
} from "./MemoryPanel";

/** 记忆管理页（M15 最小页，M20 扩展）：作品下拉、更细筛选、修订、撤销、JSON／Markdown 导出。 */
export default function MemoriesPage() {
  const [status, setStatus] = useState("active");
  const [memoryType, setMemoryType] = useState("");
  const [workId, setWorkId] = useState("");
  const [conceptId, setConceptId] = useState("");
  const [includeGlobal, setIncludeGlobal] = useState(false);
  const [includeHistory, setIncludeHistory] = useState(false);
  const worksQuery = useWorks();
  const works = worksQuery.data?.works ?? [];
  const memories = useMemories({
    status: status || undefined,
    memory_type: memoryType || undefined,
    work_id: workId || undefined,
    concept_id: conceptId || undefined,
    include_global: includeGlobal || undefined,
  });
  const items = memories.data?.items ?? [];
  const exportParams = new URLSearchParams();
  if (includeHistory) {
    exportParams.set("include_history", "true");
  }
  const exportQuery = exportParams.toString();
  const jsonHref = `/api/v1/export?format=json${exportQuery ? `&${exportQuery}` : ""}`;
  const markdownHref = `/api/v1/export?format=markdown${exportQuery ? `&${exportQuery}` : ""}`;

  return (
    <main className="page memory-page">
      <h1>记忆管理</h1>
      <div className="memory-filters">
        <label>
          状态
          <select value={status} onChange={(event) => setStatus(event.target.value)}>
            <option value="">全部</option>
            <option value="active">已确认</option>
            <option value="superseded">已被修订</option>
            <option value="revoked">已撤销</option>
          </select>
        </label>
        <label>
          类型
          <select value={memoryType} onChange={(event) => setMemoryType(event.target.value)}>
            <option value="">全部</option>
            {Object.entries(MEMORY_TYPE_LABELS).map(([value, label]) => (
              <option key={value} value={value}>{label}</option>
            ))}
          </select>
        </label>
        <label>
          作品
          <select value={workId} onChange={(event) => setWorkId(event.target.value)}>
            <option value="">全部作品</option>
            {works.map((work) => (
              <option key={work.id} value={work.id}>
                {work.title}
              </option>
            ))}
          </select>
        </label>
        <label>
          概念
          <input
            value={conceptId}
            onChange={(event) => setConceptId(event.target.value)}
            placeholder="concept_id（可空）"
          />
        </label>
        <label className="memory-check">
          <input
            type="checkbox"
            checked={includeGlobal}
            onChange={(event) => setIncludeGlobal(event.target.checked)}
          />
          含全局记忆
        </label>
        <label className="memory-check">
          <input
            type="checkbox"
            checked={includeHistory}
            onChange={(event) => setIncludeHistory(event.target.checked)}
          />
          导出包含历史版本与提案
        </label>
        <a className="button" href={jsonHref} target="_blank" rel="noreferrer">
          导出 JSON
        </a>
        <a className="button" href={markdownHref} target="_blank" rel="noreferrer">
          导出 Markdown
        </a>
      </div>
      <p className="muted">
        导出带 schema_version，不包含原书文件、源文件路径与密钥；AI 摘要与我的复述分开。
      </p>
      {memories.isError ? <p className="error" role="alert">{errorText(memories.error)}</p> : null}
      {memories.isPending ? (
        <p className="muted">正在读取记忆…</p>
      ) : items.length === 0 ? (
        <p className="muted">没有符合条件的记忆。</p>
      ) : (
        <ul className="memory-list">
          {items.map((memory) => <MemoryRow key={memory.id} memory={memory} />)}
        </ul>
      )}
    </main>
  );
}

function MemoryRow({ memory }: { memory: Memory }) {
  const revise = useReviseMemory();
  const revoke = useRevokeMemory();
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(JSON.stringify(memory.payload, null, 2));
  const error = revise.error ?? revoke.error;

  const submit = () => {
    try {
      const payload = JSON.parse(text) as Record<string, unknown>;
      revise.mutate({ memoryId: memory.id, payload }, { onSuccess: () => setEditing(false) });
    } catch {
      // 非法 JSON 不提交
    }
  };

  return (
    <li className={`memory-item status-${memory.status}`} data-testid={`memory-row-${memory.id}`}>
      <div className="memory-head">
        <span className="badge">{MEMORY_TYPE_LABELS[memory.memory_type] ?? memory.memory_type}</span>
        <span className="badge">{MEMORY_STATUS_LABELS[memory.status] ?? memory.status}</span>
        {memory.scope_work_id ? <span className="badge">{memory.scope_work_id}</span> : null}
        {memory.evidence.some((item) => item.status === "evidence_stale") ? (
          <span className="badge badge-stale">来源已删除</span>
        ) : null}
      </div>
      {editing ? (
        <textarea className="memory-edit" aria-label="编辑记忆 payload" value={text} onChange={(event) => setText(event.target.value)} />
      ) : (
        <p className="memory-text">{memorySummary(memory)}</p>
      )}
      {memory.memory_type === "concept_card" ? (
        <p className="muted memory-sub">
          AI 摘要：{String((memory.payload as Record<string, unknown>).ai_summary ?? "—")}
          {" · "}我的复述：{String((memory.payload as Record<string, unknown>).learner_paraphrase ?? "—")}
        </p>
      ) : null}
      {memory.status === "active" ? (
        <div className="memory-actions">
          <button type="button" className="button" onClick={() => (editing ? submit() : setEditing(true))}>
            {editing ? "保存修订" : "修订"}
          </button>
          <button
            type="button"
            className="button danger"
            disabled={revoke.isPending}
            onClick={() => revoke.mutate({ memoryId: memory.id })}
          >
            撤销
          </button>
        </div>
      ) : null}
      {error ? <p className="error" role="alert">{errorText(error)}</p> : null}
    </li>
  );
}
