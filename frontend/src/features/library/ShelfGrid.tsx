/** 书库封面卡片与网格（M4）。封面缺失时回退书名占位卡，不依赖派生数据可用。 */

import { Link } from "react-router-dom";

import type { DocumentSummary } from "../../api/types";
import { firstGlyph, tintFor, type ShelfItem } from "./shelf";

const PENDING_LABELS: Record<string, string> = {
  uploaded: "已上传",
  detecting: "检测格式中",
  converting: "转换格式中",
  parsing: "解析中",
  awaiting_metadata: "补全书目信息",
  indexing: "建立索引中",
  deleting: "删除中",
};

export function CoverPlaceholder({ title, subline }: { title: string; subline?: string }) {
  return (
    <div
      className="cover-placeholder"
      style={subline ? undefined : { background: tintFor(title) }}
      aria-hidden="true"
    >
      {subline ? <span className="cover-subline">{subline}</span> : <span className="cover-glyph">{firstGlyph(title)}</span>}
    </div>
  );
}

interface BookCardProps {
  item: ShelfItem;
  onDelete: (document: DocumentSummary) => void;
  onReport: (document: DocumentSummary) => void;
}

export function BookCard({ item, onDelete, onReport }: BookCardProps) {
  const { document, work } = item;
  return (
    <li className="shelf-card">
      <div className="shelf-cover">
        <Link
          className="shelf-cover-link"
          to={`/read/${document.id}`}
          aria-label={`阅读 ${work.title}`}
        >
          {document.cover_url ? (
            <img
              className="cover-image"
              src={document.cover_url}
              alt={`${work.title} 封面`}
              loading="lazy"
            />
          ) : (
            <CoverPlaceholder title={work.title} />
          )}
        </Link>
      </div>
      <div className="shelf-meta">
        <Link className="shelf-title" to={`/read/${document.id}`}>
          {work.title}
        </Link>
        <span className="shelf-subline">
          {document.translator ? `${document.translator} · ` : ""}
          {document.quality.block_count} 段
        </span>
      </div>
      <div className="shelf-actions">
        <button
          type="button"
          aria-label={`${work.title} 的解析报告`}
          onClick={() => onReport(document)}
        >
          解析报告
        </button>
        <button type="button" aria-label={`删除 ${work.title}`} onClick={() => onDelete(document)}>
          删除
        </button>
      </div>
    </li>
  );
}

export function PendingCard({ document }: { document: DocumentSummary }) {
  return (
    <li className="shelf-card is-pending" role="status">
      <div className="shelf-cover">
        <CoverPlaceholder
          title={document.work_title ?? "正在解析的书"}
          subline={PENDING_LABELS[document.status] ?? "处理中"}
        />
      </div>
      <div className="shelf-meta">
        <span className="shelf-title">{document.work_title ?? "正在解析的书"}</span>
        <span className="shelf-subline">完成后会自动出现在书库中</span>
      </div>
    </li>
  );
}

export function FailedCard({
  document,
  onDelete,
}: {
  document: DocumentSummary;
  onDelete: () => void;
}) {
  const title = document.work_title ?? "导入失败的书";
  return (
    <li className="shelf-card is-failed">
      <div className="shelf-cover">
        <CoverPlaceholder title={title} subline="导入未完成" />
      </div>
      <div className="shelf-meta">
        <span className="shelf-title">{title}</span>
        <span className="shelf-subline">重新上传同一文件即可重试</span>
      </div>
      <div className="shelf-actions">
        <button type="button" aria-label={`删除 ${title}`} onClick={onDelete}>
          删除
        </button>
      </div>
    </li>
  );
}

export function ShelfGrid({
  groups,
  onDelete,
  onReport,
}: {
  groups: { author: string; items: ShelfItem[] }[];
  onDelete: (document: DocumentSummary) => void;
  onReport: (document: DocumentSummary) => void;
}) {
  return (
    <div className="shelf">
      {groups.map((group) => (
        <section key={group.author} className="shelf-group" aria-label={`${group.author} 的作品`}>
          <h2 className="shelf-author">{group.author}</h2>
          <ul className="shelf-grid">
            {group.items.map((item) => (
              <BookCard
                key={item.document.id}
                item={item}
                onDelete={onDelete}
                onReport={onReport}
              />
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}
