import { useParams, Link } from "react-router-dom";

import { errorText } from "../../api/client";
import { useStudyTrace } from "../../api/queries";
import type { StudyTraceEvent } from "../../api/types";

const EVENT_LABELS: Record<string, string> = {
  "run.started": "开始执行",
  "run.status_changed": "状态变化",
  "run.resumed": "恢复执行",
  "model.started": "模型请求开始",
  "model.completed": "模型请求完成",
  "tool.started": "工具开始",
  "tool.finished": "工具完成",
  "evidence.collected": "收集证据",
  "answer.validation_failed": "回答校验失败",
  "answer.ready": "回答就绪",
  "memory.proposed": "记忆提案",
  "run.awaiting_confirmation": "等待用户确认",
  "run.completed": "执行完成",
  "run.failed": "执行失败",
  "run.cancelled": "已取消",
};

export function eventSummary(event: StudyTraceEvent): string {
  const type = event.event_type ?? "";
  const payload = event.payload ?? {};
  const label = EVENT_LABELS[type] ?? type;
  if (type === "tool.started" || type === "tool.finished") {
    const name = typeof payload.name === "string" ? payload.name : "未知工具";
    const step = typeof payload.step === "number" ? ` · 第 ${payload.step} 步` : "";
    if (type === "tool.finished") {
      const ok = payload.ok === true ? "成功" : "失败";
      const code = typeof payload.code === "string" ? `（${payload.code}）` : "";
      const elapsed =
        typeof payload.elapsed_ms === "number" ? ` · ${payload.elapsed_ms} ms` : "";
      return `${label}：${name} ${ok}${code}${elapsed}${step}`;
    }
    return `${label}：${name}${step}`;
  }
  if (type === "model.completed") {
    const step = typeof payload.step === "number" ? `第 ${payload.step} 步` : "";
    const finish = typeof payload.finish_reason === "string" ? ` · ${payload.finish_reason}` : "";
    return `${label}${step ? `：${step}` : ""}${finish}`;
  }
  if (type === "model.started") {
    return `${label}${typeof payload.step === "number" ? `：第 ${payload.step} 步` : ""}`;
  }
  if (type === "evidence.collected") {
    const ids = Array.isArray(payload.span_ids) ? payload.span_ids.length : 0;
    return `${label}：${ids} 条`;
  }
  if (type === "answer.validation_failed") {
    const errors = Array.isArray(payload.errors) ? payload.errors.join("、") : "";
    return `${label}${errors ? `：${errors}` : ""}`;
  }
  if (type === "run.failed") {
    const code = typeof payload.error_code === "string" ? `：${payload.error_code}` : "";
    return `${label}${code}`;
  }
  if (type === "memory.proposed") {
    const memoryType = typeof payload.memory_type === "string" ? `：${payload.memory_type}` : "";
    return `${label}${memoryType}`;
  }
  return label;
}

function graphEventSummary(event: StudyTraceEvent): string {
  const node = event.node ?? "?";
  const kind = event.event ?? "";
  const status = event.status ? ` · ${event.status}` : "";
  const elapsed = typeof event.elapsed_ms === "number" ? ` · ${event.elapsed_ms} ms` : "";
  const error = event.error_code ? ` · ${event.error_code}` : "";
  return `${node} · ${kind}${status}${elapsed}${error}`;
}

/** M21 简化 Trace 页（/runs/:runId）：合并 agent_events 与图节点事件，不展示原文与密钥。 */
export default function RunTracePage() {
  const { runId } = useParams();
  const traceQuery = useStudyTrace(runId ?? null);

  if (traceQuery.isPending) {
    return (
      <main className="page trace-page">
        <h1>运行轨迹</h1>
        <p className="muted">正在读取轨迹…</p>
      </main>
    );
  }
  if (traceQuery.isError || !traceQuery.data) {
    return (
      <main className="page trace-page">
        <h1>运行轨迹</h1>
        <p className="error" role="alert">
          无法读取运行轨迹：{errorText(traceQuery.error)}
        </p>
      </main>
    );
  }
  const trace = traceQuery.data;
  return (
    <main className="page trace-page">
      <h1>运行轨迹</h1>
      <p className="muted">
        Run：<code>{trace.run_id}</code> · 事件 {trace.events.length} 条 · 图节点事件{" "}
        {trace.graph_events.length} 条
      </p>
      <Link className="button" to="/library">
        返回书库
      </Link>

      <section className="settings-section" aria-label="事件轨迹">
        <h2>事件</h2>
        {trace.events.length === 0 ? (
          <p className="empty-state">没有事件记录。</p>
        ) : (
          <ol className="trace-list">
            {trace.events.map((event, index) => (
              <li key={`${event.sequence ?? index}-${event.event_type ?? "event"}`} className="trace-row">
                <span className="muted">#{event.sequence ?? index}</span>
                <span className="badge">{event.event_type}</span>
                <span>{eventSummary(event)}</span>
              </li>
            ))}
          </ol>
        )}
      </section>

      {trace.graph_events.length > 0 ? (
        <section className="settings-section" aria-label="图节点事件">
          <h2>图节点事件</h2>
          <ol className="trace-list">
            {trace.graph_events.map((event, index) => (
              <li key={`${event.node ?? "node"}-${index}`} className="trace-row">
                <span className="muted">#{index}</span>
                <span>{graphEventSummary(event)}</span>
              </li>
            ))}
          </ol>
        </section>
      ) : null}
    </main>
  );
}
