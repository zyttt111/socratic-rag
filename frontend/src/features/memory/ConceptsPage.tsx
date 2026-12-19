import { errorText } from "../../api/client";
import { useConcepts } from "../../api/queries";
import { memorySummary } from "./MemoryPanel";

/** 概念页（M15 最小页，spec 15.1）：概念卡、出现位置与未决问题。 */
export default function ConceptsPage() {
  const concepts = useConcepts();
  const items = concepts.data?.items ?? [];
  return (
    <main className="page concepts-page">
      <h1>概念</h1>
      {concepts.isError ? <p className="error" role="alert">{errorText(concepts.error)}</p> : null}
      {items.length === 0 ? (
        <p className="muted">还没有概念卡。批准概念卡提案后，概念会出现在这里。</p>
      ) : (
        <ul className="memory-list">
          {items.map((concept) => (
            <li key={concept.id} className="memory-item" data-testid={`concept-${concept.id}`}>
              <div className="memory-head">
                <span className="badge">{concept.canonical_name}</span>
                <span className="badge">{concept.status}</span>
                {concept.aliases.length > 0 ? (
                  <span className="muted">别名：{concept.aliases.join("、")}</span>
                ) : null}
              </div>
              {concept.cards.length === 0 ? (
                <p className="muted">暂无概念卡摘要。</p>
              ) : (
                <ul className="concept-card-list">
                  {concept.cards.map((card) => (
                    <li key={card.id}>
                      <p className="memory-text">{memorySummary(card)}</p>
                      <p className="muted memory-sub">
                        AI 摘要：{String((card.payload as Record<string, unknown>).ai_summary ?? "—")}
                        {" · "}我的复述：{String((card.payload as Record<string, unknown>).learner_paraphrase ?? "—")}
                      </p>
                    </li>
                  ))}
                </ul>
              )}
              {concept.open_questions.length > 0 ? (
                <div>
                  <h3 className="memory-section-title">未决问题</h3>
                  <ul>
                    {concept.open_questions.map((question) => <li key={question}>{question}</li>)}
                  </ul>
                </div>
              ) : null}
              <p className="muted memory-sub">出现位置：{concept.mentions.length} 处</p>
            </li>
          ))}
        </ul>
      )}
    </main>
  );
}
