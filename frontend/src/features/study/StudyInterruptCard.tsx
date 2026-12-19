import { useState } from "react";

import type { StudyInterrupt } from "../../api/types";
import type { StudyResumeBody } from "../../api/queries";

interface Props {
  interrupt: StudyInterrupt;
  memoryType?: string | null;
  busy?: boolean;
  error?: string | null;
  onSubmit: (body: StudyResumeBody) => void;
}

/** M12 中断卡（spec 15.6.1）：澄清卡（ask_user）与确认卡（await_confirmation）。 */
export function StudyInterruptCard({ interrupt, memoryType, busy, error, onSubmit }: Props) {
  const [edited, setEdited] = useState("");
  if (interrupt.kind === "ask_user") {
    return (
      <section className="study-interrupt-card" aria-label="澄清卡">
        <p className="study-interrupt-prompt">{interrupt.prompt || "请选择要使用的阅读位置。"}</p>
        {interrupt.candidates.length === 0 ? (
          <p className="muted">请补充上下文（当前没有可选的候选位置）。</p>
        ) : (
          <ul className="study-interrupt-candidates">
            {interrupt.candidates.map((candidate) => {
              const choice =
                candidate.block_id ?? candidate.document_id ?? candidate.author_key ?? "";
              if (!choice) {
                return null;
              }
              const label =
                candidate.work_title ||
                candidate.document_id ||
                candidate.author_name ||
                candidate.author_key ||
                choice;
              return (
                <li key={choice}>
                  <button
                    type="button"
                    className="button"
                    disabled={busy}
                    onClick={() => onSubmit({ decision: "select", selected_choice: choice })}
                  >
                    {label}
                    {candidate.section_path && candidate.section_path.length > 0
                      ? ` · ${candidate.section_path.join(" › ")}`
                      : ""}
                  </button>
                </li>
              );
            })}
          </ul>
        )}
        {error ? (
          <p className="error" role="alert">
            {error}
          </p>
        ) : null}
      </section>
    );
  }
  return (
    <section className="study-interrupt-card" aria-label="确认卡">
      <p className="study-interrupt-prompt">{interrupt.prompt || "请确认是否保存该记忆提案。"}</p>
      <p className="muted">
        提案：{interrupt.proposal_id ?? "—"}
        {memoryType ? `（${memoryType}）` : ""}
      </p>
      <textarea
        className="study-interrupt-edit"
        placeholder="编辑后批准：JSON payload（可选）"
        value={edited}
        onChange={(event) => setEdited(event.target.value)}
      />
      <div className="study-interrupt-actions">
        <button
          type="button"
          className="button"
          disabled={busy}
          onClick={() =>
            onSubmit({ decision: "approve", proposal_id: interrupt.proposal_id })
          }
        >
          批准
        </button>
        <button
          type="button"
          className="button"
          disabled={busy}
          onClick={() => {
            let payload: Record<string, unknown> | null = null;
            if (edited.trim()) {
              try {
                payload = JSON.parse(edited) as Record<string, unknown>;
              } catch {
                payload = null;
              }
            }
            onSubmit({
              decision: "edit_approve",
              proposal_id: interrupt.proposal_id,
              edited_payload: payload,
            });
          }}
        >
          编辑后批准
        </button>
        <button
          type="button"
          className="button"
          disabled={busy}
          onClick={() =>
            onSubmit({ decision: "reject", proposal_id: interrupt.proposal_id })
          }
        >
          拒绝
        </button>
      </div>
      {error ? (
        <p className="error" role="alert">
          {error}
        </p>
      ) : null}
    </section>
  );
}
