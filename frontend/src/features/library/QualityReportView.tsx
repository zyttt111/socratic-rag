import { errorText } from "../../api/client";
import { useDocumentDetail, useReindexDocument } from "../../api/queries";

const AUTHOR_RESOLUTION_LABELS: Record<string, string> = {
  ok: "已识别作者",
  missing: "缺少作者信息",
  fallback: "使用回退作者名",
};

const INDEX_STATUS_LABELS: Record<string, string> = {
  pending: "尚未建立（可运行 reindex 重建）",
  ready: "已建立",
  degraded: "构建失败，精确检索不可用；原文仍可阅读",
};

function Section({ title, lines }: { title: string; lines: string[] }) {
  if (lines.length === 0) return null;
  return (
    <div className="report-group">
      <h4>{title}</h4>
      <ul>
        {lines.map((line) => (
          <li key={line}>{line}</li>
        ))}
      </ul>
    </div>
  );
}

/** 解析质量报告：数值全部来自后端真实解析结果（spec 7.4）；M21 提供索引重建入口。 */
export function QualityReportView({ documentId }: { documentId: string }) {
  const detail = useDocumentDetail(documentId);
  const reindex = useReindexDocument();
  if (detail.isPending) {
    return <p className="muted">正在读取解析报告…</p>;
  }
  if (detail.error || !detail.data) {
    return <p className="error">无法读取解析报告：{errorText(detail.error)}</p>;
  }
  const report = detail.data.quality_report;
  const exactStatus = report.exact_index_status ?? report.index_status;
  const canReindex = detail.data.status === "ready";
  return (
    <div className="quality-report">
      <dl className="report-summary">
        <div>
          <dt>章节</dt>
          <dd>{report.section_count}</dd>
        </div>
        <div>
          <dt>正文段落</dt>
          <dd>{report.block_count}</dd>
        </div>
        <div>
          <dt>图片 / 表格</dt>
          <dd>
            {report.image_count} / {report.table_count}
          </dd>
        </div>
        <div>
          <dt>作者信息</dt>
          <dd>{AUTHOR_RESOLUTION_LABELS[report.author_resolution] ?? report.author_resolution}</dd>
        </div>
        <div>
          <dt>注释角色</dt>
          <dd>{report.note_role_resolution === "ok" ? "已识别" : "未识别"}</dd>
        </div>
        <div>
          <dt>目录来源</dt>
          <dd>{detail.data.toc_source}</dd>
        </div>
        <div>
          <dt>检索索引</dt>
          <dd>{INDEX_STATUS_LABELS[exactStatus] ?? exactStatus}</dd>
        </div>
      </dl>
      <div className="report-actions" data-testid="reindex-actions">
        <button
          type="button"
          className="button"
          disabled={!canReindex || reindex.isPending}
          onClick={() =>
            reindex.mutate(documentId, {
              onSuccess: () => void detail.refetch(),
            })
          }
        >
          {reindex.isPending ? "正在重建索引…" : "重建索引"}
        </button>
        <span className="muted">
          {INDEX_STATUS_LABELS[exactStatus] ?? exactStatus}
          {exactStatus === "degraded" ? "；可尝试重建" : ""}
        </span>
      </div>
      {reindex.data ? (
        <p className="muted" role="status">
          索引已重建：{reindex.data.status}（{reindex.data.row_count} 段），语义索引：
          {reindex.data.semantic_index_status}（{reindex.data.semantic_row_count} 段）
        </p>
      ) : null}
      {reindex.error ? (
        <p className="error" role="alert">
          索引重建失败：{errorText(reindex.error)}
        </p>
      ) : null}
      <Section title="解析提示" lines={report.warnings} />
      <Section title="空章节" lines={report.empty_sections} />
      <Section title="目录中未能对应正文的条目" lines={report.unmatched_toc_items} />
      <Section title="重复段落" lines={report.duplicate_blocks} />
      <Section title="未归属的注释" lines={report.orphan_notes} />
      <p className="muted">
        解析器版本：{detail.data.parser_version}
        {Object.keys(report.unhandled_html_tags).length > 0
          ? `；未处理的 HTML 标签：${Object.entries(report.unhandled_html_tags)
              .map(([tag, count]) => `${tag} × ${count}`)
              .join("、")}`
          : ""}
      </p>
      {detail.data.conversion_chain ? (
        <div className="report-group" data-testid="conversion-chain">
          <h4>格式转换</h4>
          <ul>
            <li>
              {detail.data.conversion_chain.chain.map((step) => `${step.from} → ${step.to}`).join("、")}
              {detail.data.conversion_chain.converter_version
                ? `（${detail.data.conversion_chain.converter} ${detail.data.conversion_chain.converter_version}）`
                : `（${detail.data.conversion_chain.converter}）`}
            </li>
            {detail.data.conversion_chain.warnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}
