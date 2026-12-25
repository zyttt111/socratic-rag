import { useState } from "react";
import { Link } from "react-router-dom";

import { errorText } from "../../api/client";
import { useConcept, useConcepts, useWorks } from "../../api/queries";
import type { Concept, ConceptMentionRef } from "../../api/types";
import { memorySummary } from "./MemoryPanel";

const MENTION_KIND_LABELS: Record<string, string> = {
  occurrence: "出现",
  definition_candidate: "定义候选",
  qualification: "限定候选",
};

/** 出现位置跳转 URL：与证据跳转共用 Reader Controller（`?section=&block=&start=&end=`）。 */
function mentionLink(mention: ConceptMentionRef): string {
  const params = new URLSearchParams();
  params.set("section", mention.section_id);
  params.set("block", mention.block_id);
  params.set("start", String(mention.match_start));
  params.set("end", String(mention.match_end));
  return `/read/${encodeURIComponent(mention.document_id)}?${params.toString()}`;
}

function MentionList({ conceptId }: { conceptId: string }) {
  const detail = useConcept(conceptId);
  if (detail.isPending) {
    return <p className="muted">正在读取出现位置…</p>;
  }
  if (detail.isError) {
    return (
      <p className="error" role="alert">
        无法读取出现位置：{errorText(detail.error)}
      </p>
    );
  }
  const mentions = detail.data?.mentions ?? [];
  const truncated = Boolean(
    (detail.data as (Concept & { mentions_truncated?: boolean }) | undefined)?.mentions_truncated,
  );
  if (mentions.length === 0) {
    return <p className="muted">暂无出现位置。</p>;
  }
  return (
    <>
      <ul className="concept-mention-list">
        {mentions.map((mention) => (
          <li key={mention.id} className="concept-mention" data-testid={`mention-${mention.id}`}>
            <Link to={mentionLink(mention)} className="concept-mention-text">
              {mention.exact_text}
            </Link>
            <span className="muted memory-sub">
              {mention.section_path.length > 0 ? mention.section_path.join(" / ") : "未定位章节"}
              {" · "}
              {MENTION_KIND_LABELS[mention.mention_kind] ?? mention.mention_kind}
            </span>
          </li>
        ))}
      </ul>
      {truncated ? (
        <p className="muted">出现位置过多，仅显示前 {mentions.length} 处。</p>
      ) : null}
    </>
  );
}

function ConceptItem({ concept }: { concept: Concept }) {
  const [expanded, setExpanded] = useState(false);
  return (
    <li className="memory-item" data-testid={`concept-${concept.id}`}>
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
      <div className="concept-mentions">
        <button
          type="button"
          className="link-button"
          aria-expanded={expanded}
          onClick={() => setExpanded((open) => !open)}
        >
          {expanded ? "收起出现位置" : `出现位置（${concept.mentions.length} 处）`}
        </button>
        {expanded ? <MentionList conceptId={concept.id} /> : null}
      </div>
    </li>
  );
}

/** 概念页（M15 最小页，M20 扩展）：作品筛选、概念卡、出现位置展开与跳转、未决问题。 */
export default function ConceptsPage() {
  const [workId, setWorkId] = useState("");
  const worksQuery = useWorks();
  const concepts = useConcepts(workId || undefined);
  const works = worksQuery.data?.works ?? [];
  const items = concepts.data?.items ?? [];
  return (
    <main className="page concepts-page">
      <h1>概念</h1>
      <div className="memory-filters">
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
      </div>
      {concepts.isError ? <p className="error" role="alert">{errorText(concepts.error)}</p> : null}
      {concepts.isPending ? (
        <p className="muted">正在读取概念卡…</p>
      ) : items.length === 0 ? (
        <p className="muted">还没有概念卡。批准概念卡提案后，概念会出现在这里。</p>
      ) : (
        <ul className="memory-list">
          {items.map((concept) => <ConceptItem key={concept.id} concept={concept} />)}
        </ul>
      )}
    </main>
  );
}
