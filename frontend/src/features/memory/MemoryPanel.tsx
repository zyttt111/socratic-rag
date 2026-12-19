import { useState } from "react";

import { errorText } from "../../api/client";
import {
  useApproveProposal,
  useMemoryProposals,
  useMemories,
  useRejectProposal,
  useRevokeMemory,
} from "../../api/queries";
import type { Memory, MemoryProposal } from "../../api/types";

export const MEMORY_TYPE_LABELS: Record<string, string> = {
  concept_card: "概念卡",
  learner_note: "学习笔记",
  misconception: "误解纠正",
  open_question: "未决问题",
  teaching_preference: "教学偏好",
};

export const MEMORY_STATUS_LABELS: Record<string, string> = {
  active: "已确认",
  superseded: "已被修订",
  revoked: "已撤销",
};

export function memorySummary(memory: Pick<Memory, "memory_type" | "payload">): string {
  const p = memory.payload as Record<string, unknown>;
  switch (memory.memory_type) {
    case "concept_card":
      return String(p.concept_name ?? "（未命名概念）");
    case "learner_note":
      return String(p.text ?? "");
    case "misconception":
      return String(p.summary ?? "");
    case "open_question":
      return String(p.question ?? p.query ?? p.summary ?? "");
    case "teaching_preference":
      return `${String(p.preference ?? "")}：${String(p.value ?? "")}`;
    default:
      return JSON.stringify(memory.payload);
  }
}

function ProposalItem({ proposal }: { proposal: MemoryProposal }) {
  const approve = useApproveProposal();
  const reject = useRejectProposal();
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(JSON.stringify(proposal.payload, null, 2));
  const error = approve.error ?? reject.error;

  const onEditApprove = () => {
    try {
      const parsed = JSON.parse(text) as Record<string, unknown>;
      approve.mutate({ proposalId: proposal.id, editedPayload: parsed });
    } catch {
      setEditing(false);
    }
  };

  return (
    <li className="memory-item" data-testid={`proposal-${proposal.id}`}>
      <div className="memory-head">
        <span className="badge">{MEMORY_TYPE_LABELS[proposal.memory_type] ?? proposal.memory_type}</span>
        <span className="badge badge-origin origin-ai">待确认提案</span>
      </div>
      {editing ? (
        <textarea
          className="memory-edit"
          aria-label="编辑提案 payload"
          value={text}
          onChange={(event) => setText(event.target.value)}
        />
      ) : (
        <p className="memory-text">{JSON.stringify(proposal.payload)}</p>
      )}
      <div className="memory-actions">
        <button type="button" className="button" disabled={approve.isPending} onClick={() => approve.mutate({ proposalId: proposal.id })}>
          批准
        </button>
        <button type="button" className="button" disabled={approve.isPending} onClick={() => (editing ? onEditApprove() : setEditing(true))}>
          {editing ? "提交编辑后批准" : "编辑后批准"}
        </button>
        <button type="button" className="button danger" disabled={reject.isPending} onClick={() => reject.mutate(proposal.id)}>
          拒绝
        </button>
      </div>
      {error ? (
        <p className="error" role="alert">
          {errorText(error)}
        </p>
      ) : null}
    </li>
  );
}

function MemoryItem({ memory }: { memory: Memory }) {
  const revoke = useRevokeMemory();
  return (
    <li className={`memory-item status-${memory.status}`} data-testid={`memory-${memory.id}`}>
      <div className="memory-head">
        <span className="badge">{MEMORY_TYPE_LABELS[memory.memory_type] ?? memory.memory_type}</span>
        <span className="badge">{MEMORY_STATUS_LABELS[memory.status] ?? memory.status}</span>
        {memory.evidence.some((item) => item.status === "evidence_stale") ? (
          <span className="badge badge-stale">来源已删除</span>
        ) : null}
      </div>
      <p className="memory-text">{memorySummary(memory)}</p>
      {memory.memory_type === "concept_card" ? (
        <p className="muted memory-sub">
          AI 摘要：{String((memory.payload as Record<string, unknown>).ai_summary ?? "—")}
          {" · "}我的复述：{String((memory.payload as Record<string, unknown>).learner_paraphrase ?? "—")}
        </p>
      ) : null}
      {memory.status === "active" ? (
        <div className="memory-actions">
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
      {revoke.error ? (
        <p className="error" role="alert">
          {errorText(revoke.error)}
        </p>
      ) : null}
    </li>
  );
}

/** 阅读页右栏记忆面板（M15，spec 15.3.2）：待确认提案 + 当前作品已确认记忆。 */
export function MemoryPanel({ workId }: { workId: string | null }) {
  const proposals = useMemoryProposals({ status: "pending", scope_work_id: workId ?? undefined });
  const memories = useMemories({ status: "active", work_id: workId ?? undefined });
  const pending = proposals.data?.items ?? [];
  const active = memories.data?.items ?? [];
  return (
    <section className="memory-panel" aria-label="记忆">
      <h3 className="memory-section-title">待确认提案</h3>
      {proposals.isError ? <p className="error" role="alert">{errorText(proposals.error)}</p> : null}
      {pending.length === 0 ? <p className="muted">没有待确认的记忆提案。</p> : (
        <ul className="memory-list">
          {pending.map((proposal) => <ProposalItem key={proposal.id} proposal={proposal} />)}
        </ul>
      )}
      <h3 className="memory-section-title">当前作品已确认记忆</h3>
      {memories.isError ? <p className="error" role="alert">{errorText(memories.error)}</p> : null}
      {active.length === 0 ? <p className="muted">当前作品还没有已确认的记忆。</p> : (
        <ul className="memory-list">
          {active.map((memory) => <MemoryItem key={memory.id} memory={memory} />)}
        </ul>
      )}
    </section>
  );
}
